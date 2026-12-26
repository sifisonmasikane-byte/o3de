"""Read-only Task 001 inventory tests; synthetic files are not O3DE builds."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import o3de_task001_preflight as preflight  # noqa: E402


class Task001PreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def _write_structural_fixture(self) -> None:
        (self.root / "scripts").mkdir()
        (self.root / "scripts" / "verify_headless_build.sh").write_text("# test fixture only\n", encoding="utf-8")
        (self.root / "CMakePresets.json").write_text(json.dumps({
            "version": 6,
            "configurePresets": [{
                "name": "linux-ninja-headless",
                "generator": "Ninja",
                "binaryDir": "${sourceDir}/build/headless",
            }],
        }), encoding="utf-8")

    def _mock_environment(self, *, missing: set[str] = frozenset(), free: int = 5 * 1024**3):
        def which(name: str):
            return None if name in missing else f"/synthetic-bin/{name}"
        return (
            mock.patch.object(preflight.platform, "system", return_value="Linux"),
            mock.patch.object(preflight.shutil, "which", side_effect=which),
            mock.patch.object(preflight.shutil, "disk_usage", return_value=SimpleNamespace(free=free)),
        )

    def test_inventory_uses_shutil_which_and_reports_missing_tools(self) -> None:
        self._write_structural_fixture()
        patches = self._mock_environment(missing={"clang", "clang++", "ctest"})
        with patches[0], patches[1] as which, patches[2]:
            report = preflight.evaluate(self.root)
        self.assertEqual(report["preflight_status"], "BLOCKED")
        self.assertIn("tool:clang", report["missing_prerequisites"])
        self.assertIn("tool:clang++", report["missing_prerequisites"])
        self.assertIn("tool:ctest", report["missing_prerequisites"])
        self.assertTrue(report["blocker_summary"])
        self.assertNotIn("tool:cmake", report["missing_prerequisites"])
        self.assertEqual({call.args[0] for call in which.call_args_list}, set(preflight.REQUIRED_TOOLS))
        self.assertEqual(report["disk"]["available_bytes"], 5 * 1024**3)
        self.assertFalse(report["disk"]["recommendation_is_absolute_gate"])
        self.assertFalse(report["execution_performed"])

    def test_all_synthetic_tools_present_still_blocked_by_unestablished_gates(self) -> None:
        self._write_structural_fixture()
        patches = self._mock_environment(free=120 * 1024**3)
        with patches[0], patches[1], patches[2]:
            report = preflight.evaluate(self.root)
        self.assertEqual(report["preflight_status"], "BLOCKED")
        self.assertEqual(report["missing_prerequisites"], [])
        self.assertTrue(report["unimplemented_gates"])
        self.assertTrue(any(gate["status"] == "NOT_ESTABLISHED" for gate in report["gates"]))
        self.assertEqual(report["build_result"], "NOT_RUN")
        self.assertEqual(report["ctest_result"], "NOT_RUN")
        self.assertFalse(report["completion_eligible"])
        self.assertFalse(report["disk"]["recommendation_is_absolute_gate"])

    def test_duplicate_json_keys_block_preset_even_if_other_inventory_is_present(self) -> None:
        (self.root / "scripts").mkdir()
        (self.root / "scripts" / "verify_headless_build.sh").write_text("# fixture\n", encoding="utf-8")
        (self.root / "CMakePresets.json").write_text(
            '{"version":6,"configurePresets":[],"configurePresets":[]}', encoding="utf-8")
        patches = self._mock_environment()
        with patches[0], patches[1], patches[2]:
            report = preflight.evaluate(self.root)
        preset = next(gate for gate in report["gates"] if gate["id"] == "preset:linux-ninja-headless")
        self.assertEqual(preset["status"], "BLOCKED")
        self.assertEqual(report["preflight_status"], "BLOCKED")


if __name__ == "__main__":
    unittest.main()
