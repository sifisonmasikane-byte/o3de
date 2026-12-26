"""Tests for the standalone O3DE queue metadata module (stdlib only)."""
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from scripts import o3de_queue as queue


class O3DEQueueTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.initial = {
            "schema_version": "1.0.0",
            "project": "test queue",
            "execution_policy": {"continuous_auto_chain": True},
            "active_task": "TASK-001",
            "queued_tasks": ["TASK-001", "TASK-002", "TASK-003"],
            "completed_tasks": [],
            "credit_status": {"state": "READY", "untouched": 7},
        }
        self.state_path.write_text(json.dumps(self.initial), encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    @property
    def state_path(self):
        return self.root / queue.STATE_FILENAME

    def test_claim_head_complete_advances_and_preserves_other_fields(self):
        claim = queue.claim_next(self.root, "worker-A")
        self.assertEqual(claim["task_id"], "TASK-001")
        self.assertEqual(claim["worker_id"], "worker-A")
        self.assertGreaterEqual(len(claim["claim_id"]), 32)
        with self.assertRaises(queue.ClaimError):
            queue.claim_next(self.root, "worker-B")

        state = queue.complete_task(self.root, claim["task_id"], claim["claim_id"])
        self.assertEqual(state["completed_tasks"], ["TASK-001"])
        self.assertEqual(state["queued_tasks"], ["TASK-002", "TASK-003"])
        self.assertEqual(state["active_task"], "TASK-002")
        self.assertEqual(state["credit_status"], self.initial["credit_status"])
        self.assertEqual(state["execution_policy"], self.initial["execution_policy"])
        # A retry after an uncertain response is idempotent and cannot duplicate completion.
        replay = queue.complete_task(self.root, claim["task_id"], claim["claim_id"])
        self.assertEqual(replay["completed_tasks"], ["TASK-001"])
        self.assertEqual(replay["queued_tasks"], ["TASK-002", "TASK-003"])

    def test_o3de_task_completion_is_rejected_without_mutating_claim_or_queue(self):
        o3de_tasks = ["O3DE-TASK-001", "O3DE-TASK-002"]
        state = {**self.initial, "active_task": o3de_tasks[0], "queued_tasks": o3de_tasks}
        self.state_path.write_text(json.dumps(state), encoding="utf-8")
        claim = queue.claim_next(self.root, "worker-O3DE")
        before = self.state_path.read_bytes()

        with self.assertRaisesRegex(queue.ClaimError, "independently reviewed acceptance validator"):
            queue.complete_task(self.root, claim["task_id"], claim["claim_id"])

        self.assertEqual(self.state_path.read_bytes(), before)
        persisted = queue.read_state(self.root)
        self.assertEqual(persisted["queued_tasks"], o3de_tasks)
        self.assertEqual(persisted["completed_tasks"], [])
        self.assertEqual(persisted[queue.CLAIM_FIELD], claim)

    def test_wrong_token_and_wrong_task_fail_closed(self):
        claim = queue.claim_next(self.root, "worker")
        with self.assertRaises(queue.ClaimError):
            queue.complete_task(self.root, claim["task_id"], "x" * 48)
        with self.assertRaises(queue.ClaimError):
            queue.release_claim(self.root, "TASK-002", claim["claim_id"])
        self.assertEqual(queue.read_state(self.root)["active_task"], "TASK-001")
        self.assertEqual(queue.read_state(self.root)["_queue_claim"]["claim_id"], claim["claim_id"])

    def test_release_is_retryable_and_keeps_head_available(self):
        first = queue.claim_next(self.root, "worker-A")
        released = queue.release_claim(self.root, first["task_id"], first["claim_id"])
        self.assertEqual(released["active_task"], "TASK-001")
        self.assertEqual(released["queued_tasks"], self.initial["queued_tasks"])
        replay = queue.release_claim(self.root, first["task_id"], first["claim_id"])
        self.assertEqual(replay, released)
        second = queue.claim_next(self.root, "worker-B")
        self.assertEqual(second["task_id"], first["task_id"])
        self.assertNotEqual(second["claim_id"], first["claim_id"])

    def test_no_automatic_stale_claim_takeover(self):
        claim = queue.claim_next(self.root, "worker-A")
        with self.assertRaises(queue.ClaimError):
            queue.claim_next(self.root, "worker-A")
        persisted = queue.read_state(self.root)
        self.assertEqual(persisted["_queue_claim"], claim)

    def test_concurrent_claims_allow_exactly_one_winner(self):
        barrier = threading.Barrier(12)
        successes = []
        failures = []
        guard = threading.Lock()

        def attempt(index):
            barrier.wait()
            try:
                result = queue.claim_next(self.root, f"worker-{index}")
                with guard:
                    successes.append(result)
            except queue.ClaimError as exc:
                with guard:
                    failures.append(exc)

        threads = [threading.Thread(target=attempt, args=(i,)) for i in range(12)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertTrue(all(not thread.is_alive() for thread in threads))
        self.assertEqual(len(successes), 1)
        self.assertEqual(len(failures), 11)
        self.assertEqual(queue.read_state(self.root)["_queue_claim"], successes[0])

    def test_update_state_accepts_mutation_and_preserves_unrelated_fields(self):
        def mutate(state):
            state["credit_status"]["state"] = "PAUSED"
        state = queue.update_state(self.root, mutate)
        self.assertEqual(state["credit_status"], {"state": "PAUSED", "untouched": 7})
        self.assertEqual(state["queued_tasks"], self.initial["queued_tasks"])
        self.assertEqual(state["project"], "test queue")

    def test_update_state_rejects_invalid_order_or_duplicates_without_write(self):
        original = self.state_path.read_bytes()
        with self.assertRaises(queue.StateError):
            queue.update_state(self.root, lambda state: state.update({"active_task": "TASK-002"}))
        self.assertEqual(self.state_path.read_bytes(), original)
        with self.assertRaises(queue.StateError):
            queue.update_state(self.root, lambda state: state["queued_tasks"].append("TASK-001"))
        self.assertEqual(self.state_path.read_bytes(), original)

    def test_generic_update_cannot_bypass_claimed_completion_protocol(self):
        original = self.state_path.read_bytes()
        with self.assertRaises(queue.StateError):
            queue.update_state(self.root, lambda state: state.update({
                "queued_tasks": ["TASK-002", "TASK-003"],
                "completed_tasks": ["TASK-001"],
                "active_task": "TASK-002",
            }))
        self.assertEqual(self.state_path.read_bytes(), original)

    def test_invalid_json_and_duplicate_json_keys_are_rejected(self):
        self.state_path.write_text('{"queued_tasks": [', encoding="utf-8")
        with self.assertRaises(queue.StateError):
            queue.read_state(self.root)
        self.state_path.write_text('{"active_task": null, "active_task": null}', encoding="utf-8")
        with self.assertRaises(queue.StateError):
            queue.read_state(self.root)

    def test_interrupted_atomic_replace_leaves_original_state_intact(self):
        original_bytes = self.state_path.read_bytes()
        with mock.patch.object(queue.os, "replace", side_effect=OSError("simulated interruption")):
            with self.assertRaises(OSError):
                queue.update_state(self.root, lambda state: state["credit_status"].update({"state": "BROKEN"}))
        self.assertEqual(self.state_path.read_bytes(), original_bytes)
        self.assertEqual(queue.read_state(self.root)["credit_status"]["state"], "READY")
        self.assertEqual(list(self.root.glob(".STATE.json.*.tmp")), [])

    def test_state_symlink_is_rejected(self):
        outside = self.root.parent / (self.root.name + "-outside.json")
        outside.write_text(json.dumps(self.initial), encoding="utf-8")
        self.state_path.unlink()
        self.state_path.symlink_to(outside)
        try:
            with self.assertRaises(queue.StateError):
                queue.read_state(self.root)
        finally:
            self.state_path.unlink(missing_ok=True)
            outside.unlink(missing_ok=True)

    def test_empty_queue_has_null_active_task_and_no_claim(self):
        self.state_path.write_text(json.dumps({**self.initial, "active_task": None,
                                               "queued_tasks": []}), encoding="utf-8")
        self.assertIsNone(queue.claim_next(self.root, "worker"))


if __name__ == "__main__":
    unittest.main()
