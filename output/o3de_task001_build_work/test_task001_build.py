import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import task001_build as c

class CandidateGuardTests(unittest.TestCase):
    def test_requires_exact_targets_no_fallback(self):
        actual = {"AzCore", "AzFramework", "Gem.Atom_RHI_Null.Private", "AzTestRunner", "AzCore.Tests"}
        self.assertEqual(c.resolve_targets(actual), list(c.EXPECTED_TARGETS))
        with self.assertRaises(c.GateError):
            c.resolve_targets(actual - {"AzCore.Tests"})

    def test_ninja_inventory_parses_target_names_only(self):
        self.assertEqual(c.target_names("AzCore: phony\nfoo.cc.o: CXX_COMPILER\n"), {"AzCore", "foo.cc.o"})

    def test_only_azcore_test_suite_selected(self):
        found = c.select_azcore_ctest_names([
            {"name": "AzCore.Tests"}, {"name": "AzCore.Tests.sandbox"},
            {"name": "AzFramework.Tests"}, {"name": "SomeAzCore.Tests.extra"}])
        self.assertEqual(found, ["AzCore.Tests", "AzCore.Tests.sandbox"])
        with self.assertRaises(c.GateError):
            c.select_azcore_ctest_names([{"name": "AzFramework.Tests"}])

    def test_zero_ctest_is_not_success(self):
        with self.assertRaises(c.GateError):
            c.assert_ctest_passed("100% tests passed, 0 tests failed out of 0", 0)

    def test_failed_ctest_is_not_success(self):
        with self.assertRaises(c.GateError):
            c.assert_ctest_passed("50% tests passed, 1 tests failed out of 2", 0)

    def test_nonzero_ctest_count_required(self):
        self.assertEqual(c.assert_ctest_passed("100% tests passed, 0 tests failed out of 7", 0), 7)

    def test_wrong_source_pin_fails_before_git_or_downloads(self):
        with self.assertRaisesRegex(c.GateError, "immutable pin"):
            c.check_source(Path("/no/source"), "0" * 40)

    def test_disk_gate_fails_closed_before_source_access(self):
        with tempfile.TemporaryDirectory() as td:
            with patch.object(c, "disk_gib", return_value=69.99):
                with self.assertRaisesRegex(c.GateError, "70 GiB"):
                    c.preflight(Path(td) / "missing", Path(td), c.PINNED_SHA)

    def test_preset_never_overwrites_existing_user_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "CMakeUserPresets.json"
            p.write_text("keep", encoding="utf-8")
            with self.assertRaisesRegex(c.GateError, "refusing overwrite"):
                c.write_overlay(Path(td))
            self.assertEqual(p.read_text(encoding="utf-8"), "keep")

if __name__ == "__main__":
    unittest.main(verbosity=2)
