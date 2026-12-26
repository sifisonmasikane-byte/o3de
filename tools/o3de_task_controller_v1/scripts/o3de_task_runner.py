#!/usr/bin/env python3
"""Fail-closed sequential local task runner for the O3DE candidate.

Only registered built-in actions are executable; no config-driven code, shell,
or provider access. POSIX-only. Actions must not spawn subprocesses. Task 001 is
connected only to a fail-closed preflight: it does not configure, build, test,
write metrics, or call an LLM. Timeout, abnormal exit, uncertain action results,
and cleanup uncertainty retain the queue claim for manual reconciliation;
completion errors are never auto-released/retried.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
from pathlib import Path
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts import o3de_queue as queue  # noqa: E402
from scripts import o3de_task001_preflight as task001_preflight  # noqa: E402
from scripts.o3de_task_runner_config import load_config  # noqa: E402
from scripts import o3de_task_runner_task001 as task001_policy  # noqa: E402

TASK_001_ID = task001_policy.TASK_001_ID
TASK_001_ACTION = task001_policy.TASK_001_ACTION
TASK_001_UNIMPLEMENTED_GATES = task001_policy.TASK_001_UNIMPLEMENTED_GATES
_validate_queue_state = task001_policy._validate_queue_state
_task_001_preflight_report = task001_policy._task_001_preflight_report
_task_001_block_reason = task001_policy._task_001_block_reason

def _task_001_headless_build_baseline(root: str, task_id: str) -> tuple[str, str]:
    return task001_policy.execute_task_001(
        root, task_id, _validate_queue_state, _task_001_preflight_report, _task_001_block_reason
    )

ACTIONS = {
    "validate_queue_state": _validate_queue_state,
    "task_001_headless_build_baseline": _task_001_headless_build_baseline,
}

MAX_TIMEOUT_SEC = 60
TERMINATE_GRACE_SEC = 0.25
KILL_GRACE_SEC = 0.25


def _child_run(action_id: str, root: str, task_id: str, pipe: Any) -> None:
    try:
        result = ACTIONS[action_id](root, task_id)
        if type(result) is tuple and len(result) == 2 and isinstance(result[1], str):
            if type(result[0]) is bool:
                status = "success" if result[0] is True else "failure"
                payload = (status, result[1][:800])
            elif type(result[0]) is str and result[0] == "uncertain":
                payload = ("uncertain", result[1][:800])
            else:
                payload = ("uncertain", "invalid action result")
        else:
            payload = ("uncertain", "invalid action result")
        pipe.send(payload)
    except BaseException:
        try:
            pipe.send(("uncertain", "built-in action raised an error"))
        except (BrokenPipeError, EOFError, OSError):
            pass
    finally:
        pipe.close()


def _validate_tasks(tasks: dict[str, dict[str, Any]]) -> None:
    if not isinstance(tasks, dict):
        raise ValueError("tasks must be an object")
    for task_id, spec in tasks.items():
        if not isinstance(task_id, str) or not task_id or task_id != task_id.strip():
            raise ValueError("task IDs must be non-empty trimmed strings")
        if not isinstance(spec, dict) or set(spec) != {"action", "timeout_sec"}:
            raise ValueError("each task must specify only action and timeout_sec")
        action = spec["action"]
        if not isinstance(action, str) or action not in ACTIONS:
            raise ValueError("task requests an unapproved action")
        if task_id.startswith("O3DE-TASK-") and action == "validate_queue_state":
            raise ValueError("smoke validation cannot be bound to an O3DE task")
        if task_id == TASK_001_ID and action != TASK_001_ACTION:
            raise ValueError("O3DE-TASK-001 must use task_001_headless_build_baseline")
        if action == TASK_001_ACTION and task_id != TASK_001_ID:
            raise ValueError("task_001_headless_build_baseline is reserved for O3DE-TASK-001")
        timeout = spec["timeout_sec"]
        if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= MAX_TIMEOUT_SEC:
            raise ValueError(f"timeout_sec must be an integer from 1 to {MAX_TIMEOUT_SEC}")


class TaskRunner:
    def __init__(self, root: os.PathLike[str] | str, tasks: dict[str, dict[str, Any]], worker_id: str = "local-runner"):
        self.root = Path(root).resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError("queue root must be a directory")
        if not isinstance(worker_id, str) or not worker_id or worker_id != worker_id.strip():
            raise ValueError("worker_id must be a non-empty trimmed string")
        _validate_tasks(tasks)
        self.tasks = {key: dict(value) for key, value in tasks.items()}
        self.worker_id = worker_id

    def _execute(self, action_id: str, task_id: str, timeout_sec: int) -> tuple[str, str]:
        """Return success/failure/uncertain; never imply success without clean exit."""
        try:
            ctx = multiprocessing.get_context("fork")
            parent, child = ctx.Pipe(duplex=False)
            proc = ctx.Process(target=_child_run, args=(action_id, str(self.root), task_id, child), daemon=True)
            proc.start()
        except Exception:
            try:
                parent.close()
                child.close()
            except (UnboundLocalError, OSError):
                pass
            return "uncertain", "action process could not start"
        child.close()
        proc.join(timeout_sec)
        if proc.is_alive():
            try:
                proc.terminate()
                proc.join(TERMINATE_GRACE_SEC)
                if proc.is_alive():
                    if not hasattr(proc, "kill"):
                        parent.close()
                        return "uncertain", "timeout; process cleanup unavailable"
                    proc.kill()
                    proc.join(KILL_GRACE_SEC)
                if proc.is_alive():
                    parent.close()
                    return "uncertain", "timeout; process cleanup uncertain"
            except Exception:
                parent.close()
                return "uncertain", "timeout; process cleanup uncertain"
            parent.close()
            return "uncertain", "action timed out; claim retained for reconciliation"
        try:
            if proc.exitcode != 0:
                return "uncertain", "child exited abnormally; claim retained for reconciliation"
            if not parent.poll():
                return "uncertain", "child exited without a result"
            result = parent.recv()
            if (type(result) is tuple and len(result) == 2 and type(result[0]) is str
                    and result[0] in {"success", "failure", "uncertain"} and isinstance(result[1], str)):
                return result
            return "uncertain", "invalid child result"
        except (EOFError, OSError):
            return "uncertain", "child result unavailable"
        finally:
            parent.close()

    def run_once(self) -> dict[str, Any]:
        # Read first so an already claimed head is reported as busy before the
        # static Task 001 gate. This read does not claim or modify STATE.json.
        state = queue.read_state(self.root)
        if state.get(queue.CLAIM_FIELD) is not None:
            return {"status": "busy", "task_id": state[queue.CLAIM_FIELD]["task_id"], "completed": False}
        if not state["queued_tasks"]:
            return {"status": "empty", "completed": False}
        head_task = state["queued_tasks"][0]
        head_spec = self.tasks.get(head_task)
        if (head_task == TASK_001_ID and head_spec is not None
                and head_spec["action"] == TASK_001_ACTION):
            report = _task_001_preflight_report(self.root)
            return {
                "status": "blocked",
                "task_id": TASK_001_ID,
                "reason": _task_001_block_reason(report),
                "preflight": report,
                "blocker_summary": report.get("blocker_summary", report.get("blockers", [])),
                "missing_prerequisites": report.get("missing_prerequisites", []),
                "unimplemented_gates": report.get("unimplemented_gates", []),
                "completed": False,
            }
        try:
            claim = queue.claim_next(self.root, self.worker_id)
        except queue.ClaimError:
            return {"status": "busy", "task_id": head_task, "completed": False}
        if claim is None:
            return {"status": "empty", "completed": False}
        task_id, claim_id = claim["task_id"], claim["claim_id"]
        spec = self.tasks.get(task_id)
        if spec is None:
            try:
                queue.release_claim(self.root, task_id, claim_id)
                return {"status": "unconfigured", "task_id": task_id, "completed": False}
            except Exception:
                return {"status": "release_uncertain", "task_id": task_id, "completed": False}
        outcome, message = self._execute(spec["action"], task_id, spec["timeout_sec"])
        if outcome == "uncertain":
            return {"status": "execution_uncertain", "task_id": task_id, "reason": message, "completed": False}
        if outcome == "failure":
            try:
                queue.release_claim(self.root, task_id, claim_id)
            except Exception:
                return {"status": "release_uncertain", "task_id": task_id, "completed": False}
            return {"status": "failed", "task_id": task_id, "reason": message, "completed": False}
        try:
            queue.complete_task(self.root, task_id, claim_id)
        except Exception:
            # Completion may have committed despite an error; preserve token for reconciliation.
            return {"status": "completion_uncertain", "task_id": task_id, "completed": False}
        return {"status": "completed", "task_id": task_id, "message": message, "completed": True}

    def run_until_blocked(self, max_tasks: int | None = None) -> dict[str, Any]:
        if max_tasks is not None and (isinstance(max_tasks, bool) or not isinstance(max_tasks, int) or max_tasks < 1):
            raise ValueError("max_tasks must be a positive integer")
        completed: list[str] = []
        while max_tasks is None or len(completed) < max_tasks:
            result = self.run_once()
            if result["status"] != "completed":
                blocked = {"status": result["status"], "completed_tasks": completed, "stopped_on": result.get("task_id")}
                if "reason" in result:
                    blocked["reason"] = result["reason"]
                return blocked
            completed.append(result["task_id"])
        return {"status": "limit_reached", "completed_tasks": completed, "stopped_on": None}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--config", required=True, help="safe relative JSON config path beneath --root")
    parser.add_argument("--worker-id", default="local-runner")
    args = parser.parse_args()
    try:
        root = args.root.resolve(strict=True)
        tasks = load_config(root, args.config)
        result = TaskRunner(root, tasks, args.worker_id).run_until_blocked()
    except (OSError, ValueError, queue.QueueError, json.JSONDecodeError) as exc:
        print(json.dumps({"status": "configuration_or_state_error", "error": str(exc)}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in {"empty", "limit_reached"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
