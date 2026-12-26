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
    def test_task_001_static_preclaim_block_is_repeatable_and_does_not_mutate_state(self) -> None:
        task_id = "O3DE-TASK-001"
        self._write_state([task_id, "O3DE-TASK-002"])
        config = {task_id: {"action": runner_mod.TASK_001_ACTION, "timeout_sec": 5}}
        runner = runner_mod.TaskRunner(self.root, config)
        before = self.state_path.read_bytes()
        first = runner.run_once()
        second = runner.run_once()
        chain_result = runner.run_until_blocked()
        self.assertEqual(first["status"], "blocked")
        self.assertEqual(second["status"], "blocked")
        self.assertFalse(first["completed"])
        for gate in runner_mod.TASK_001_UNIMPLEMENTED_GATES:
            self.assertIn(gate, first["reason"])
        self.assertEqual(chain_result["status"], "blocked")
        self.assertEqual(chain_result["stopped_on"], task_id)
        self.assertEqual(chain_result["reason"], first["reason"])
        self.assertEqual(first["preflight"]["preflight_status"], "BLOCKED")
        self.assertFalse(first["preflight"]["execution_performed"])
        self.assertFalse(first["preflight"]["completion_eligible"])
        self.assertTrue(first["missing_prerequisites"] or first["unimplemented_gates"])
        self.assertFalse(first["preflight"]["source_checkout_established"])
        self.assertEqual(self.state_path.read_bytes(), before)
        state = queue.read_state(self.root)
        self.assertEqual(state["queued_tasks"], [task_id, "O3DE-TASK-002"])
        self.assertEqual(state["completed_tasks"], [])
        self.assertNotIn(queue.CLAIM_FIELD, state)
        self.assertFalse((self.root / "benchmarks" / "latest_o3de_benchmark.json").exists())
    def test_task_001_existing_claim_returns_busy_before_static_block(self) -> None:
        task_id = "O3DE-TASK-001"
        self._write_state([task_id])
        config = {task_id: {"action": runner_mod.TASK_001_ACTION, "timeout_sec": 5}}
        runner = runner_mod.TaskRunner(self.root, config)
        claim = queue.claim_next(self.root, "prior-worker")
        before = self.state_path.read_bytes()
        result = runner.run_once()
        self.assertEqual(result["status"], "busy")
        self.assertEqual(result["task_id"], task_id)
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertEqual(queue.read_state(self.root)[queue.CLAIM_FIELD]["claim_id"], claim["claim_id"])
    def test_task_001_does_not_trust_mocked_gates_or_synthetic_artifacts(self) -> None:
        task_id = "O3DE-TASK-001"
        self._write_state([task_id])
        claim = queue.claim_next(self.root, "test-worker")
        benchmarks = self.root / "benchmarks"
        benchmarks.mkdir()
        # These fabricated files deliberately claim all gates pass. The runner
        # must not read them as proof or let a mocked queue probe produce success.
        (benchmarks / "latest_o3de_benchmark.json").write_text(
            json.dumps({"configure": "PASS", "build": "PASS", "ctest": {"discovered": 7, "passed": 7}, "synthetic": True}),
            encoding="utf-8",
        )
        with mock.patch.object(runner_mod, "_validate_queue_state", return_value=(True, "mocked pass")), \
             mock.patch("subprocess.run", side_effect=AssertionError("commands must not run")) as run:
            result = runner_mod._task_001_headless_build_baseline(str(self.root), task_id)
        run.assert_not_called()
        self.assertEqual(result[0], "uncertain")
        self.assertIn("task-wide LLM benchmark (integration NOT CONFIGURED)", result[1])
        state = queue.read_state(self.root)
        self.assertEqual(state["completed_tasks"], [])
        self.assertEqual(state[queue.CLAIM_FIELD]["claim_id"], claim["claim_id"])
    def test_task_001_rejects_wrong_id_or_missing_claim_without_completion(self) -> None:
        task_id = "O3DE-TASK-001"
        self._write_state([task_id])
        wrong = runner_mod._task_001_headless_build_baseline(str(self.root), "TASK-1")
        self.assertEqual(wrong[0], "uncertain")
        self.assertIn("rejects any task ID", wrong[1])
        missing_claim = runner_mod._task_001_headless_build_baseline(str(self.root), task_id)
        self.assertEqual(missing_claim[0], "uncertain")
        state = queue.read_state(self.root)
        self.assertEqual(state["queued_tasks"], [task_id])
        self.assertEqual(state["completed_tasks"], [])
        self.assertNotIn(queue.CLAIM_FIELD, state)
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
