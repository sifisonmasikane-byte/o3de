#!/usr/bin/env python3
"""Fail-closed sequential local task runner for the O3DE candidate.

Only registered built-in actions are executable; no config-driven code, shell,
or provider access. POSIX-only. Deadlines bound the direct child, not descendants:
current built-ins are read-only and must not spawn processes. Timeout, abnormal
exit, malformed action results and cleanup uncertainty retain the queue claim for
manual reconciliation; completion errors are never auto-released/retried.
"""
from __future__ import annotations

import argparse
import json
import multiprocessing
import os
from pathlib import Path
import stat
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from scripts import o3de_queue as queue  # noqa: E402

MAX_TIMEOUT_SEC = 60
MAX_CONFIG_BYTES = 64 * 1024
TERMINATE_GRACE_SEC = 0.25
KILL_GRACE_SEC = 0.25


def _validate_queue_state(root: str, task_id: str) -> tuple[bool, str]:
    """Read-only deterministic smoke action; validates the claimed queue head."""
    state = queue.read_state(root)
    claim = state.get(queue.CLAIM_FIELD)
    valid = (state.get("active_task") == task_id and state.get("queued_tasks", [None])[0] == task_id
             and isinstance(claim, dict) and claim.get("task_id") == task_id
             and task_id not in state.get("completed_tasks", []))
    return (True, "queue state valid") if valid else (False, "queue state validation failed")


# Deliberately small allow-list. New actions require an explicit code review.
ACTIONS = {"validate_queue_state": _validate_queue_state}


def _child_run(action_id: str, root: str, task_id: str, pipe: Any) -> None:
    try:
        result = ACTIONS[action_id](root, task_id)
        if (type(result) is tuple and len(result) == 2 and type(result[0]) is bool
                and isinstance(result[1], str)):
            status = "success" if result[0] is True else "failure"
            payload = (status, result[1][:160])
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


def load_config(root: Path, relative_path: str) -> dict[str, dict[str, Any]]:
    """Open each path component relative to pinned directory fds (POSIX only)."""
    if os.name != "posix" or not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY") or os.open not in os.supports_dir_fd:
        raise ValueError("safe descriptor-relative config access unavailable")
    if not isinstance(relative_path, str) or not relative_path or "\x00" in relative_path:
        raise ValueError("config path must be a safe relative path")
    parts = relative_path.split("/")
    if relative_path.startswith("/") or any(part in ("", ".", "..") for part in parts):
        raise ValueError("config path must be a safe relative path beneath --root")
    root = Path(root).resolve(strict=True)
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current_fd = os.open(root, directory_flags)
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, directory_flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=current_fd)
    finally:
        os.close(current_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_CONFIG_BYTES:
            raise ValueError("config must be a regular file no larger than 64 KiB")
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            data = stream.read(MAX_CONFIG_BYTES + 1)
        if len(data) > MAX_CONFIG_BYTES:
            raise ValueError("config exceeds 64 KiB")
        raw = json.loads(data.decode("utf-8"), object_pairs_hook=_unique_pairs)
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(raw, dict) or set(raw) != {"tasks"} or not isinstance(raw["tasks"], dict):
        raise ValueError("config must contain only a tasks object")
    return raw["tasks"]


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate config key")
        result[key] = value
    return result


def _validate_tasks(tasks: dict[str, dict[str, Any]]) -> None:
    if not isinstance(tasks, dict):
        raise ValueError("tasks must be an object")
    for task_id, spec in tasks.items():
        if not isinstance(task_id, str) or not task_id or task_id != task_id.strip():
            raise ValueError("task IDs must be non-empty trimmed strings")
        if not isinstance(spec, dict) or set(spec) != {"action", "timeout_sec"}:
            raise ValueError("each task must specify only action and timeout_sec")
        if not isinstance(spec["action"], str) or spec["action"] not in ACTIONS:
            raise ValueError("task requests an unapproved action")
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
            if (type(result) is tuple and len(result) == 2 and result[0] in {"success", "failure", "uncertain"}
                    and isinstance(result[1], str)):
                return result
            return "uncertain", "invalid child result"
        except (EOFError, OSError):
            return "uncertain", "child result unavailable"
        finally:
            parent.close()

    def run_once(self) -> dict[str, Any]:
        try:
            claim = queue.claim_next(self.root, self.worker_id)
        except queue.ClaimError:
            return {"status": "busy", "completed": False}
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
                return {"status": result["status"], "completed_tasks": completed, "stopped_on": result.get("task_id")}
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
