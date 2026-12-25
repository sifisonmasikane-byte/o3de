"""Offline-only task-runner tests; all queue writes use temporary roots."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import o3de_queue as queue  # noqa: E402
from scripts import o3de_task_runner as runner_mod  # noqa: E402


def _slow_action(root: str, task_id: str) -> tuple[bool, str]:
    time.sleep(2)
    return True, "unexpected completion"


def _truthy_action(root: str, task_id: str):
    return (1, "truthy is not True")


def _false_action(root: str, task_id: str) -> tuple[bool, str]:
    return False, "validation found a mismatch"


def _send_success_then_crash(action_id: str, root: str, task_id: str, pipe) -> None:
    pipe.send(("success", "reported success"))
    pipe.close()
    os._exit(7)


class TaskRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state_path = self.root / "STATE.json"
        self._write_state(["TASK-1", "TASK-2"])
        self.tasks = {task: {"action": "validate_queue_state", "timeout_sec": 3}
                      for task in ("TASK-1", "TASK-2")}

    def _write_state(self, queued: list[str]) -> None:
        state = {"schema_version": "1.0", "active_task": queued[0] if queued else None,
                 "queued_tasks": queued, "completed_tasks": [], "credit_status": {"state": "READY"},
                 "private_value": "never serialize"}
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def test_builtin_validation_succeeds_and_advances_queue(self) -> None:
        runner = runner_mod.TaskRunner(self.root, self.tasks)
        result = runner.run_until_blocked(max_tasks=2)
        self.assertEqual(result, {"status": "limit_reached", "completed_tasks": ["TASK-1", "TASK-2"], "stopped_on": None})
        state = queue.read_state(self.root)
        self.assertEqual(state["completed_tasks"], ["TASK-1", "TASK-2"])
        self.assertEqual(state["queued_tasks"], [])
        self.assertIsNone(state["active_task"])
        self.assertNotIn("private_value", json.dumps(result))
        self.assertEqual(runner.run_once()["status"], "empty")

    def test_exact_false_action_result_releases_without_completion(self) -> None:
        with mock.patch.dict(runner_mod.ACTIONS, {"test_false": _false_action}):
            tasks = {"TASK-1": {"action": "test_false", "timeout_sec": 2}}
            result = runner_mod.TaskRunner(self.root, tasks).run_once()
        self.assertEqual(result["status"], "failed")
        state = queue.read_state(self.root)
        self.assertEqual(state["completed_tasks"], [])
        self.assertEqual(state["queued_tasks"], ["TASK-1", "TASK-2"])
        self.assertNotIn(queue.CLAIM_FIELD, state)
        self.assertEqual(state[queue.RECEIPTS_FIELD][0]["outcome"], "released")

    def test_release_error_is_reported_not_success(self) -> None:
        runner = runner_mod.TaskRunner(self.root, self.tasks)
        with mock.patch.object(runner, "_execute", return_value=("failure", "known failure")):
            with mock.patch.object(queue, "release_claim", side_effect=OSError("release failed")):
                result = runner.run_once()
        self.assertEqual(result["status"], "release_uncertain")
        self.assertFalse(result["completed"])
        self.assertEqual(queue.read_state(self.root)["completed_tasks"], [])

    def test_completion_errors_before_or_after_commit_are_not_released(self) -> None:
        for commits_first in (False, True):
            with self.subTest(commits_first=commits_first):
                self._write_state(["TASK-1", "TASK-2"])
                runner = runner_mod.TaskRunner(self.root, self.tasks)
                real_complete = queue.complete_task
                def uncertain(root, task_id, claim_id):
                    if commits_first:
                        real_complete(root, task_id, claim_id)
                    raise OSError("simulated response loss")
                with mock.patch.object(queue, "complete_task", side_effect=uncertain):
                    result = runner.run_once()
                state = queue.read_state(self.root)
                self.assertEqual(result["status"], "completion_uncertain")
                self.assertFalse(result["completed"])
                if commits_first:
                    self.assertEqual(state["completed_tasks"], ["TASK-1"])
                else:
                    self.assertEqual(state["completed_tasks"], [])
                    self.assertEqual(state[queue.CLAIM_FIELD]["task_id"], "TASK-1")
                self.assertFalse(any(r["outcome"] == "released" for r in state.get(queue.RECEIPTS_FIELD, [])))

    def test_unconfigured_task_is_released_not_marked_successful(self) -> None:
        result = runner_mod.TaskRunner(self.root, {}).run_once()
        state = queue.read_state(self.root)
        self.assertEqual(result["status"], "unconfigured")
        self.assertEqual(state["completed_tasks"], [])
        self.assertEqual(state["queued_tasks"][0], "TASK-1")
        self.assertEqual(state[queue.RECEIPTS_FIELD][0]["outcome"], "released")

    def test_existing_claim_collision_fails_closed_without_mutation(self) -> None:
        claim = queue.claim_next(self.root, "other-worker")
        before = self.state_path.read_bytes()
        result = runner_mod.TaskRunner(self.root, self.tasks).run_once()
        self.assertEqual(result["status"], "busy")
        self.assertEqual(self.state_path.read_bytes(), before)
        queue.release_claim(self.root, claim["task_id"], claim["claim_id"])

    def test_concurrent_runner_cannot_execute_same_queue_head(self) -> None:
        entered, proceed = threading.Event(), threading.Event()
        first_runner = runner_mod.TaskRunner(self.root, self.tasks, "worker-A")
        second_runner = runner_mod.TaskRunner(self.root, self.tasks, "worker-B")
        original = first_runner._execute

        def paused(*args):
            entered.set()
            self.assertTrue(proceed.wait(5))
            return original(*args)

        first_runner._execute = paused
        results: list[dict] = []
        thread = threading.Thread(target=lambda: results.append(first_runner.run_once()))
        thread.start()
        self.assertTrue(entered.wait(5))
        collided = second_runner.run_once()
        proceed.set()
        thread.join(10)
        self.assertFalse(thread.is_alive())
        self.assertEqual(collided["status"], "busy")
        self.assertEqual(results[0]["status"], "completed")
        state = queue.read_state(self.root)
        self.assertEqual(state["completed_tasks"], ["TASK-1"])
        self.assertEqual(state["queued_tasks"][0], "TASK-2")

    def test_timeout_retains_claim_and_blocks_automatic_retry(self) -> None:
        with mock.patch.dict(runner_mod.ACTIONS, {"test_slow": _slow_action}):
            cfg = {"TASK-1": {"action": "test_slow", "timeout_sec": 1}}
            runner = runner_mod.TaskRunner(self.root, cfg)
            result = runner.run_once()
            self.assertEqual(result["status"], "execution_uncertain")
            self.assertIn("timed out", result["reason"])
            state = queue.read_state(self.root)
            self.assertEqual(state["completed_tasks"], [])
            self.assertEqual(state[queue.CLAIM_FIELD]["task_id"], "TASK-1")
            self.assertEqual(runner.run_once()["status"], "busy")

    def test_success_message_then_abnormal_child_exit_is_uncertain(self) -> None:
        runner = runner_mod.TaskRunner(self.root, self.tasks)
        with mock.patch.object(runner_mod, "_child_run", _send_success_then_crash):
            result = runner.run_once()
        self.assertEqual(result["status"], "execution_uncertain")
        self.assertFalse(result["completed"])
        state = queue.read_state(self.root)
        self.assertEqual(state["completed_tasks"], [])
        self.assertEqual(state[queue.CLAIM_FIELD]["task_id"], "TASK-1")

    def test_truthy_non_bool_action_result_never_completes(self) -> None:
        with mock.patch.dict(runner_mod.ACTIONS, {"test_truthy": _truthy_action}):
            runner = runner_mod.TaskRunner(self.root, {"TASK-1": {"action": "test_truthy", "timeout_sec": 2}})
            result = runner.run_once()
        self.assertEqual(result["status"], "execution_uncertain")
        self.assertFalse(result["completed"])
        self.assertEqual(queue.read_state(self.root)["completed_tasks"], [])
        self.assertIn(queue.CLAIM_FIELD, queue.read_state(self.root))

    def test_crashed_worker_after_claim_leaves_claim_for_reconciliation(self) -> None:
        runner = runner_mod.TaskRunner(self.root, self.tasks)
        with mock.patch.object(runner, "_execute", side_effect=SystemExit("worker crash")):
            with self.assertRaises(SystemExit):
                runner.run_once()
        state = queue.read_state(self.root)
        self.assertEqual(state["completed_tasks"], [])
        self.assertEqual(state[queue.CLAIM_FIELD]["task_id"], "TASK-1")
        self.assertEqual(runner.run_once()["status"], "busy")

    def test_unapproved_action_and_invalid_timeout_rejected(self) -> None:
        with self.assertRaises(ValueError):
            runner_mod.TaskRunner(self.root, {"TASK-1": {"action": "shell", "timeout_sec": 2}})
        with self.assertRaises(ValueError):
            runner_mod.TaskRunner(self.root, {"TASK-1": {"action": "validate_queue_state", "timeout_sec": True}})

    def test_config_loading_rejects_parent_traversal_and_symlinks(self) -> None:
        with self.assertRaises(ValueError):
            runner_mod.load_config(self.root, "../outside.json")
        outside = Path(self.temp.name).parent / (Path(self.temp.name).name + "-config.json")
        outside.write_text('{"tasks":{}}', encoding="utf-8")
        link = self.root / "link.json"
        try:
            link.symlink_to(outside)
            with self.assertRaises((OSError, ValueError)):
                runner_mod.load_config(self.root, "link.json")
            nested = self.root / "nested"
            nested.mkdir()
            (nested / "config.json").write_text('{"tasks":{}}', encoding="utf-8")
            nested_link = self.root / "nested-link"
            nested_link.symlink_to(nested, target_is_directory=True)
            with self.assertRaises((OSError, ValueError)):
                runner_mod.load_config(self.root, "nested-link/config.json")
        finally:
            (self.root / "nested-link").unlink(missing_ok=True)
            link.unlink(missing_ok=True)
            outside.unlink(missing_ok=True)

    def test_invalid_queue_state_is_rejected_before_any_claim_or_completion(self) -> None:
        self.state_path.write_text('{"active_task":"TASK-2","queued_tasks":["TASK-1"],"completed_tasks":[]}', encoding="utf-8")
        with self.assertRaises(queue.StateError):
            runner_mod.TaskRunner(self.root, {"TASK-1": self.tasks["TASK-1"]}).run_once()
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["completed_tasks"], [])
        self.assertNotIn(queue.CLAIM_FIELD, saved)


if __name__ == "__main__":
    unittest.main()
