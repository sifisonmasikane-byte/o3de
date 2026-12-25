"""Unit tests for the offline O3DE upload/benchmark intake controller."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_o3de_llm_benchmark.py"
spec = importlib.util.spec_from_file_location("o3de_controller", SCRIPT)
controller = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(controller)


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def put(self, name: str, data: bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def check(self, *names: str) -> list[str]:
        files, errors = controller.collect_files(self.root, names)
        return controller.validate_files(self.root, files, errors)

    def test_valid_python_and_strict_json_pass(self):
        self.put("scripts/tool.py", b"value = 3\n")
        self.put("Assets/demo.setreg", b'{"Console": {"Enabled": true}}\n')
        self.put("Gem/gem.json", b'{"gem_name": "DemoGem"}\n')
        self.assertEqual([], self.check("scripts", "Assets", "Gem"))

    def test_invalid_python_fails(self):
        self.put("bad.py", b"def unfinished(:\n  pass\n")
        self.assertTrue(any("Python syntax" in error for error in self.check("bad.py")))

    def test_invalid_and_nonstandard_json_fail(self):
        self.put("bad.json", b'{"ok": NaN}')
        self.put("bad.setreg", b'{invalid}')
        errors = self.check("bad.json", "bad.setreg")
        self.assertEqual(2, sum("invalid strict UTF-8 JSON" in error for error in errors))

    def test_crlf_and_todo_fail(self):
        self.put("CMakeLists.txt", b"project(Demo)\r\n")
        self.put("src/main.cpp", b"/" + b"/ TODO remove this\nint main() { return 0; }\n")
        errors = self.check("CMakeLists.txt", "src")
        self.assertTrue(any("CRLF" in error for error in errors))
        self.assertTrue(any("TODO" in error for error in errors))

    def test_secret_content_and_private_key_filename_fail(self):
        self.put("config.env", b"API_KEY = \"abCDefghijklmnop123456\"\n")
        self.put("certs/client.pem", b"not even a real key\n")
        self.put(".env", b"EMPTY=1\n")
        errors = self.check("config.env", "certs", ".env")
        self.assertTrue(any(".env: forbidden" in error for error in errors))
        self.assertTrue(any("hardcoded secret" in error for error in errors))
        self.assertTrue(any("forbidden key/credential file" in error for error in errors))

    def test_symlink_is_not_followed(self):
        outside = self.root.parent / (self.root.name + "-outside.txt")
        outside.write_text("outside", encoding="utf-8")
        tree = self.root / "tree"
        tree.mkdir()
        link = tree / "outside-link"
        try:
            link.symlink_to(outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        try:
            files, errors = controller.collect_files(self.root, ["tree"])
            self.assertEqual([], files)
            self.assertTrue(any("symlink rejected" in error for error in errors))
        finally:
            outside.unlink(missing_ok=True)

    def test_manifest_has_exact_byte_hash_and_excludes_itself(self):
        data = b"source bytes\x00\xff\n"
        self.put("src/input.bin", data)
        output = self.root / "sha256-manifest.json"
        files, errors = controller.collect_files(self.root, ["src"], exclude=output)
        self.assertEqual([], errors)
        manifest = controller.make_manifest(self.root, files, output)
        controller.write_manifest(self.root, manifest, "sha256-manifest.json")
        stored = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual("sha256", stored["algorithm"])
        self.assertEqual([{
            "path": "src/input.bin",
            "size_bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
        }], stored["files"])
        self.assertNotIn("sha256-manifest.json", [entry["path"] for entry in stored["files"]])

    def test_symlinked_input_is_rejected_without_reading_target(self):
        target = self.put("real.txt", b"safe")
        link = self.root / "link.txt"
        try:
            link.symlink_to(target)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        files, errors = controller.collect_files(self.root, ["link.txt"])
        self.assertEqual([], files)
        self.assertTrue(any("symlink" in error for error in errors))


if __name__ == "__main__":
    unittest.main(verbosity=2)
