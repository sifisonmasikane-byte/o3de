#!/usr/bin/env python3
"""Offline credit-status watchdog; it never contacts providers or runs tasks."""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from typing import Any, Callable

VALID_STATUSES = {"READY", "LIMITED", "UNKNOWN"}
UTC = _dt.timezone.utc


def _utc_now() -> _dt.datetime:
    return _dt.datetime.now(UTC)


def _parse_time(value: Any) -> _dt.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _safe_relative(root: Path, rel_value: Any) -> Path:
    """Resolve a relative target without following symlinks inside the root."""
    if not isinstance(rel_value, str) or not rel_value or "\\x00" in rel_value:
        raise ValueError("resume_file must be a non-empty relative path")
    rel = Path(rel_value)
    if rel.is_absolute() or any(part in ("", ".", "..") for part in rel.parts):
        raise ValueError("resume_file must stay beneath --root")
    target = root / rel
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError("symlink in resume_file path")
    if not target.parent.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
    # Recheck after mkdir, and reject non-directory parents.
    current = root
    for part in rel.parts[:-1]:
        current = current / part
        if current.is_symlink() or not current.is_dir():
            raise ValueError("unsafe resume_file parent")
    return target


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    """Durably replace a same-directory JSON file without following its leaf."""
    if path.is_symlink():
        raise ValueError("refusing symlink checkpoint")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if path.is_symlink():
            raise ValueError("checkpoint path became a symlink")
        os.replace(tmp, path)
        try:
            dir_fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            # Directory fsync is not supported on every platform.
            pass
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass


def _contains_symlink(path: Path) -> bool:
    """Check every existing component without resolving away symlinks."""
    absolute = Path(os.path.abspath(path))
    current = Path(absolute.anchor)
    for part in absolute.parts[1:]:
        current = current / part
        try:
            if current.is_symlink():
                return True
        except OSError:
            return True
    return False


def _load_probe(probe_path: Path | None, providers: list[str], max_age_sec: int,
                now: _dt.datetime | None = None) -> dict[str, str]:
    """Read an explicitly supplied local synthetic status file; fail closed."""
    unknown = {name: "UNKNOWN" for name in providers}
    if probe_path is None or _contains_symlink(probe_path):
        return unknown
    try:
        raw = json.loads(probe_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or set(raw) != {"observed_at", "providers"}:
            return unknown
        observed = _parse_time(raw.get("observed_at"))
        now = now or _utc_now()
        if observed is None or (now - observed).total_seconds() < 0 or (now - observed).total_seconds() > max_age_sec:
            return unknown
        values = raw.get("providers")
        if not isinstance(values, dict) or set(values) != set(providers):
            return unknown
        if any(not isinstance(v, str) or v not in VALID_STATUSES for v in values.values()):
            return unknown
        return dict(values)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
        return unknown


def _queue_view(state: dict[str, Any]) -> dict[str, Any]:
    """Strictly project queue task IDs/statuses; omit arbitrary state and secrets."""
    queue = {}
    for key in ("active_task", "queued_tasks", "completed_tasks"):
        value = state.get(key)
        if key == "active_task":
            if value is not None and not isinstance(value, str):
                raise ValueError("active_task must be a task ID or null")
            queue[key] = value
        else:
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                raise ValueError(f"{key} must contain task IDs")
            queue[key] = list(value)
    return queue


def _read_resume_path(root: Path, state: dict[str, Any]) -> Path:
    credit = state.get("credit_status")
    if not isinstance(credit, dict):
        raise ValueError("STATE.json credit_status must be an object")
    return _safe_relative(root, credit.get("resume_file"))


def run_once(root: Path, probe_file: Path | None, max_probe_age_sec: int = 600) -> dict[str, Any]:
    """Observe local statuses and atomically update credit state/checkpoint.

    update_state's mutator is the synchronization boundary: the checkpoint is
    captured and replaced while that state lock is held. It is a point-in-time,
    informational resume snapshot, never replayed over live queue state.
    """
    root = root.resolve(strict=True)
    if not root.is_dir():
        raise ValueError("--root must be a directory")
    # Import only the shared locking/atomic state API; never edit STATE.json here.
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from scripts.o3de_queue import read_state, update_state

    state = read_state(root)
    policy = state.get("execution_policy")
    if not isinstance(policy, dict) or not isinstance(policy.get("fallback_order"), list):
        raise ValueError("STATE.json execution_policy.fallback_order is invalid")
    providers = policy["fallback_order"]
    if not providers or any(not isinstance(p, str) or not p for p in providers) or len(set(providers)) != len(providers):
        raise ValueError("fallback_order must contain unique provider IDs")
    if not isinstance(max_probe_age_sec, int) or max_probe_age_sec < 1:
        raise ValueError("max probe age must be positive")
    statuses = _load_probe(probe_file, providers, max_probe_age_sec)
    selected = next((p for p in providers if statuses[p] == "READY"), None)
    overall = "READY" if selected else "WAITING"
    captured: dict[str, Any] = {}

    def mutate(current: dict[str, Any]) -> None:
        # Re-read authoritative state inside lock; use only the declared API.
        credit = current.get("credit_status")
        if not isinstance(credit, dict):
            raise ValueError("STATE.json credit_status must be an object")
        checkpoint = _read_resume_path(root, current)
        if current.get("execution_policy", {}).get("fallback_order") != providers:
            raise ValueError("fallback_order changed during probe; retry")
        credit["state"] = overall
        credit["probe_source"] = "synthetic_local_only"
        credit["provider_status"] = dict(statuses)
        credit["selected_provider"] = selected
        credit["observed_at"] = _utc_now().isoformat().replace("+00:00", "Z")
        view = _queue_view(current)
        captured.update({"state": overall, "selected_provider": selected, "provider_status": dict(statuses)})
        if overall == "WAITING":
            payload = {
                "schema_version": "1.0.0",
                "credit_state": "WAITING",
                "provider_status": dict(statuses),
                "queue": view,
                "checkpointed_at": _utc_now().isoformat().replace("+00:00", "Z"),
            }
            _atomic_json(checkpoint, payload)
            captured["checkpoint"] = str(checkpoint)

    update_state(root, mutate)
    # Confirm update API result as needed without taking a second, unlocked snapshot.
    captured["status"] = "No provider integration or task execution performed."
    return captured


def _poll_interval(root: Path) -> int:
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from scripts.o3de_queue import read_state
    state = read_state(root)
    value = state.get("execution_policy", {}).get("watchdog_poll_interval_sec")
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError("watchdog_poll_interval_sec must be a positive integer")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="candidate queue root")
    parser.add_argument("--probe-file", type=Path,
                        help="explicit local synthetic JSON status input; missing means UNKNOWN")
    parser.add_argument("--max-probe-age-sec", type=int, default=600)
    parser.add_argument("--once", action="store_true", help="perform one offline observation")
    args = parser.parse_args(argv)
    try:
        root = args.root.resolve(strict=True)
        while True:
            result = run_once(root, args.probe_file, args.max_probe_age_sec)
            print(json.dumps(result, sort_keys=True))
            if args.once:
                return 0
            time.sleep(_poll_interval(root))
    except (OSError, ValueError, ImportError, KeyError, TypeError) as exc:
        print(f"credit_watchdog: fail-closed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
