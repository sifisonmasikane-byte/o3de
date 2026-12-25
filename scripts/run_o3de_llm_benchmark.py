#!/usr/bin/env python3
"""Offline, fail-closed intake checks and SHA-256 manifest for O3DE candidates.

This controller does not contact an LLM, upload files, build O3DE, enqueue work,
or push to Git. It reports those activities as not run rather than implying success.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
from pathlib import Path, PurePosixPath
from typing import Iterable

MAX_FILE_BYTES = 10 * 1024 * 1024
TEXT_EXTENSIONS = {
    ".py", ".sh", ".bash", ".zsh", ".cmake", ".c", ".cc", ".cpp", ".cxx",
    ".h", ".hh", ".hpp", ".hxx", ".ixx", ".m", ".mm",
}
FORBIDDEN_NAMES = {
    "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "id_ed25519_sk",
    "known_hosts", "authorized_keys", "credentials.json", "service-account.json",
}
FORBIDDEN_EXTENSIONS = {".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".ppk"}
SECRET_PATTERNS = [
    re.compile(rb"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----"),
    re.compile(rb"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(rb"\b(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
    re.compile(rb"\bxox[baprs]-[A-Za-z0-9-]{16,}\b"),
    re.compile(
        rb"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|password|passwd|"
        rb"client[_-]?secret|secret[_-]?key)\b\s*[:=]\s*['\"]?"
        rb"(?!\$\{|%[A-Z_]+%|<|\b(?:none|null|false|true|example|changeme|change_me|"
        rb"placeholder|redacted|your[_-].*?)\b)[A-Za-z0-9_./+=:-]{8,}"
    ),
]


class IntakeError(Exception):
    """Expected, user-correctable intake or filesystem error."""


def strict_json(data: bytes, display: str) -> None:
    try:
        text = data.decode("utf-8")
        json.loads(text, parse_constant=lambda value: (_ for _ in ()).throw(
            ValueError(f"non-standard JSON constant {value}")))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise IntakeError(f"{display}: invalid strict UTF-8 JSON ({exc})") from exc


def _safe_root(root_arg: str | Path) -> Path:
    raw = Path(root_arg).expanduser()
    if raw.is_symlink():
        raise IntakeError(f"root is a symlink: {raw}")
    try:
        root = raw.resolve(strict=True)
    except OSError as exc:
        raise IntakeError(f"cannot resolve root {raw}: {exc}") from exc
    if not root.is_dir():
        raise IntakeError(f"root is not a directory: {root}")
    return root


def _relative_path(root: Path, value: str | Path) -> Path:
    rel = Path(value)
    if rel.is_absolute() or not rel.parts or any(part in {"..", ""} for part in rel.parts):
        raise IntakeError(f"path must be a safe relative path under root: {value}")
    candidate = root / rel
    # Check every component without resolving through a symlink.
    current = root
    for part in rel.parts:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except FileNotFoundError as exc:
            raise IntakeError(f"path does not exist: {value}") from exc
        except OSError as exc:
            raise IntakeError(f"cannot inspect {value}: {exc}") from exc
        if stat.S_ISLNK(mode):
            raise IntakeError(f"symlink path rejected: {value}")
    try:
        candidate.resolve(strict=True).relative_to(root)
    except (OSError, ValueError) as exc:
        raise IntakeError(f"path escapes root or cannot be resolved: {value}") from exc
    return candidate


def collect_files(root: Path, inputs: Iterable[str | Path], exclude: Path | None = None) -> tuple[list[Path], list[str]]:
    found: dict[str, Path] = {}
    errors: list[str] = []
    excluded = exclude.relative_to(root).as_posix() if exclude is not None else None

    def walk(path: Path) -> None:
        rel = path.relative_to(root).as_posix()
        if rel == excluded:
            return
        try:
            mode = path.lstat().st_mode
        except OSError as exc:
            errors.append(f"{rel}: cannot inspect ({exc})")
            return
        if stat.S_ISLNK(mode):
            errors.append(f"{rel}: symlink rejected")
            return
        if stat.S_ISDIR(mode):
            try:
                entries = sorted(os.scandir(path), key=lambda entry: entry.name)
            except OSError as exc:
                errors.append(f"{rel}: cannot list directory ({exc})")
                return
            for entry in entries:
                walk(path / entry.name)
            return
        if not stat.S_ISREG(mode):
            errors.append(f"{rel}: not a regular file")
            return
        found[rel] = path

    for item in inputs:
        try:
            path = _relative_path(root, item)
        except IntakeError as exc:
            errors.append(str(exc))
            continue
        walk(path)
    return [found[key] for key in sorted(found)], errors


def _forbidden_file(path: Path) -> bool:
    name = path.name.lower()
    return (name in FORBIDDEN_NAMES or name == ".env" or name.startswith(".env.")
            or path.suffix.lower() in FORBIDDEN_EXTENSIONS)


def validate_files(root: Path, files: Iterable[Path], prior_errors: Iterable[str] = (), max_bytes: int = MAX_FILE_BYTES) -> list[str]:
    errors = list(prior_errors)
    for path in files:
        rel = path.relative_to(root).as_posix()
        if _forbidden_file(path):
            errors.append(f"{rel}: forbidden key/credential file")
            continue
        try:
            size = path.stat().st_size
            if size > max_bytes:
                errors.append(f"{rel}: exceeds size limit ({size} > {max_bytes} bytes)")
                continue
            data = path.read_bytes()
        except OSError as exc:
            errors.append(f"{rel}: cannot read ({exc})")
            continue

        if path.suffix.lower() in TEXT_EXTENSIONS or path.name == "CMakeLists.txt":
            if b"\r\n" in data:
                errors.append(f"{rel}: CRLF line endings are not allowed")
        cpp_todo_marker = b"/" + b"/\\s*TODO\\b"
        if re.search(cpp_todo_marker, data, re.IGNORECASE):
            errors.append(f"{rel}: unresolved C++ TODO marker")
        for pattern in SECRET_PATTERNS:
            if pattern.search(data):
                errors.append(f"{rel}: possible hardcoded secret detected")
                break

        if path.suffix.lower() == ".py":
            try:
                ast.parse(data.decode("utf-8"), filename=rel)
            except (UnicodeDecodeError, SyntaxError) as exc:
                errors.append(f"{rel}: Python syntax/UTF-8 error ({exc})")
        if path.name == "gem.json" or path.suffix.lower() in {".json", ".setreg"}:
            try:
                strict_json(data, rel)
            except IntakeError as exc:
                errors.append(str(exc))
    return errors


def make_manifest(root: Path, files: Iterable[Path], output: Path) -> dict[str, object]:
    output_rel = output.relative_to(root).as_posix()
    rows = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        if rel == output_rel:
            continue
        digest = hashlib.sha256()
        size = 0
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
                size += len(block)
        rows.append({"path": rel, "size_bytes": size, "sha256": digest.hexdigest()})
    return {"algorithm": "sha256", "files": rows, "manifest_version": 1}


def write_manifest(root: Path, manifest: dict[str, object], output_arg: str) -> Path:
    output = _relative_path_for_output(root, output_arg)
    if output.exists() and output.is_dir():
        raise IntakeError(f"manifest output is a directory: {output_arg}")
    payload = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd, temporary = tempfile.mkstemp(prefix=".o3de-manifest-", dir=str(output.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, output)
    except Exception:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise
    return output


def _relative_path_for_output(root: Path, value: str) -> Path:
    rel = Path(value)
    if rel.is_absolute() or not rel.parts or any(part in {"..", ""} for part in rel.parts):
        raise IntakeError(f"manifest output must be a safe relative path under root: {value}")
    parent = root
    for part in rel.parts[:-1]:
        parent = parent / part
        if parent.is_symlink() or not parent.is_dir():
            raise IntakeError(f"manifest output parent is missing or unsafe: {value}")
    output = root / rel
    if output.is_symlink():
        raise IntakeError(f"manifest output is a symlink: {value}")
    try:
        output.resolve(strict=False).relative_to(root)
    except (OSError, ValueError) as exc:
        raise IntakeError(f"manifest output escapes root: {value}") from exc
    return output


def run_validate(args: argparse.Namespace) -> int:
    root = _safe_root(args.root)
    files, errors = collect_files(root, args.paths)
    errors = validate_files(root, files, errors, args.max_bytes)
    if errors:
        print("VALIDATION FAIL")
        for error in errors:
            print(f"- {error}")
        print("LLM: NOT RUN; upload: NOT RUN; build: NOT RUN; push: NOT RUN")
        return 1
    print(f"VALIDATION PASS: {len(files)} file(s) checked (format/security intake only)")
    print("LLM: NOT RUN; upload: NOT RUN; build: NOT RUN; push: NOT RUN")
    return 0


def run_manifest(args: argparse.Namespace) -> int:
    root = _safe_root(args.root)
    output = _relative_path_for_output(root, args.output)
    files, errors = collect_files(root, args.paths, exclude=output)
    if errors:
        print("MANIFEST FAIL")
        for error in errors:
            print(f"- {error}")
        return 1
    try:
        manifest = make_manifest(root, files, output)
        written = write_manifest(root, manifest, args.output)
    except (OSError, IntakeError) as exc:
        print(f"MANIFEST FAIL: {exc}")
        return 1
    print(f"MANIFEST WRITTEN: {written.relative_to(root).as_posix()} ({len(manifest['files'])} input file(s), SHA-256)")
    print("This records byte hashes only; it is not an upload, build, or benchmark result.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    validate = sub.add_parser("validate", help="offline fail-closed checks for existing files")
    validate.add_argument("--root", required=True, help="candidate root directory")
    validate.add_argument("--paths", nargs="+", required=True, help="existing relative file(s)/directory(ies) under root")
    validate.add_argument("--max-bytes", type=int, default=MAX_FILE_BYTES, help=f"maximum size per file (default {MAX_FILE_BYTES})")
    validate.set_defaults(func=run_validate)
    manifest = sub.add_parser("manifest", help="write byte-accurate SHA-256 manifest (no self-entry)")
    manifest.add_argument("--root", required=True, help="candidate root directory")
    manifest.add_argument("--paths", nargs="+", required=True, help="existing relative file(s)/directory(ies) under root")
    manifest.add_argument("--output", default="sha256-manifest.json", help="manifest path relative to root")
    manifest.set_defaults(func=run_manifest)
    status = sub.add_parser("status", help="show unavailable integrations without pretending to benchmark")
    status.set_defaults(func=lambda _args: (print("LLM integration: NOT CONFIGURED; benchmark: NOT RUN; upload: NOT RUN; build: NOT RUN; push: NOT RUN") or 0))
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except IntakeError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
