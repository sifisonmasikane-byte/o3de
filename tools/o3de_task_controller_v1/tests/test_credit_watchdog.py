"""Offline-only tests for the credit watchdog; all state lives in tempdirs."""
from __future__ import annotations

import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.credit_watchdog import run_once  # noqa: E402
from scripts.o3de_queue import read_state  # noqa: E402

PROVIDERS = [
    "PRIMARY_CLOUD_LLM",
    "FREE_TIER_FALLBACK_LLM",
    "LOCAL_OLLAMA",
    "ZERO_CREDIT_DETERMINISTIC_FALLBACK",
]


class CreditWatchdogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name) / "queue"
        self.root.mkdir()
        self.state_path = self.root / "STATE.json"
        self._write_state()

    def _write_state(self, resume_file: str = ".agent_checkpoint/RESUME_STATE.json") -> None:
        state = {
            "schema_version": "1.0.0",
            "execution_policy": {
                "fallback_order": PROVIDERS,
                "watchdog_poll_interval_sec": 180,
            },
            "active_task": "TASK-1",
            "queued_tasks": ["TASK-1", "TASK-2"],
            "completed_tasks": [],
            "credit_status": {"state": "READY", "resume_file": resume_file},
            "private_token": "must-not-enter-checkpoint",
        }
        self.state_path.write_text(json.dumps(state), encoding="utf-8")

    def _probe(self, statuses: dict[str, str], *, observed_at: datetime | None = None) -> Path:
        path = self.root / "synthetic_status.json"
        body = {
            "observed_at": (observed_at or datetime.now(timezone.utc)).isoformat(),
            "providers": statuses,
        }
        path.write_text(json.dumps(body), encoding="utf-8")
        return path

    def test_missing_or_malformed_probe_fails_closed(self) -> None:
        missing = run_once(self.root, None)
        self.assertEqual(missing["state"], "WAITING")
        self.assertIsNone(missing["selected_provider"])
        malformed = self.root / "bad.json"
        malformed.write_text("{not json", encoding="utf-8")
        result = run_once(self.root, malformed)
        self.assertEqual(set(result["provider_status"].values()), {"UNKNOWN"})
        self.assertEqual(read_state(self.root)["credit_status"]["state"], "WAITING")

    def test_limited_402_like_result_never_selects_provider(self) -> None:
        probe = self._probe({provider: "LIMITED" for provider in PROVIDERS})
        result = run_once(self.root, probe)
        self.assertEqual(result["state"], "WAITING")
        self.assertIsNone(result["selected_provider"])
        self.assertTrue(Path(result["checkpoint"]).is_file())

    def test_selects_first_ready_in_declared_fallback_order(self) -> None:
        statuses = {
            PROVIDERS[0]: "LIMITED",
            PROVIDERS[1]: "READY",
            PROVIDERS[2]: "READY",
            PROVIDERS[3]: "UNKNOWN",
        }
        result = run_once(self.root, self._probe(statuses))
        self.assertEqual(result["selected_provider"], PROVIDERS[1])
        self.assertEqual(result["state"], "READY")
        self.assertEqual(read_state(self.root)["credit_status"]["selected_provider"], PROVIDERS[1])

    def test_observed_ready_resumes_status_without_replaying_checkpoint(self) -> None:
        waiting = run_once(self.root, None)
        self.assertEqual(waiting["state"], "WAITING")
        saved_before = json.loads(self.state_path.read_text(encoding="utf-8"))
        ready = {provider: "UNKNOWN" for provider in PROVIDERS}
        ready[PROVIDERS[2]] = "READY"
        result = run_once(self.root, self._probe(ready))
        state_after = read_state(self.root)
        self.assertEqual(result["selected_provider"], PROVIDERS[2])
        self.assertEqual(state_after["credit_status"]["state"], "READY")
        self.assertEqual(state_after["queued_tasks"], saved_before["queued_tasks"])
        self.assertTrue(Path(waiting["checkpoint"]).exists())

    def test_stale_and_symlinked_probe_are_unknown(self) -> None:
        stale = self._probe({provider: "READY" for provider in PROVIDERS},
                            observed_at=datetime.now(timezone.utc) - timedelta(hours=1))
        result = run_once(self.root, stale, max_probe_age_sec=60)
        self.assertEqual(set(result["provider_status"].values()), {"UNKNOWN"})
        outside = Path(self.temp.name) / "outside.json"
        outside.write_text(stale.read_text(encoding="utf-8"), encoding="utf-8")
        link = self.root / "linked.json"
        link.symlink_to(outside)
        result = run_once(self.root, link)
        self.assertEqual(set(result["provider_status"].values()), {"UNKNOWN"})

    def test_unsafe_resume_paths_rejected_without_writing_outside_root(self) -> None:
        outside = Path(self.temp.name) / "outside.json"
        self._write_state("../outside.json")
        with self.assertRaises(ValueError):
            run_once(self.root, None)
        self.assertFalse(outside.exists())
        self._write_state("linked/RESUME.json")
        (self.root / "linked").symlink_to(Path(self.temp.name), target_is_directory=True)
        with self.assertRaises(ValueError):
            run_once(self.root, None)
        self.assertFalse(outside.exists())

    def test_checkpoint_is_atomic_minimal_and_contains_queue_snapshot(self) -> None:
        result = run_once(self.root, None)
        checkpoint = Path(result["checkpoint"])
        payload = json.loads(checkpoint.read_text(encoding="utf-8"))
        self.assertEqual(payload["credit_state"], "WAITING")
        self.assertEqual(payload["queue"], {
            "active_task": "TASK-1",
            "queued_tasks": ["TASK-1", "TASK-2"],
            "completed_tasks": [],
        })
        self.assertEqual(set(payload["provider_status"].values()), {"UNKNOWN"})
        self.assertNotIn("private_token", json.dumps(payload))
        self.assertEqual(os.stat(checkpoint).st_mode & 0o777, 0o600)
        self.assertEqual(list(checkpoint.parent.glob("*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
