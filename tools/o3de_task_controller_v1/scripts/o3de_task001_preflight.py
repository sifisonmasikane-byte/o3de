#!/usr/bin/env python3
"""Read-only, fail-closed Task 001 prerequisite/evidence inventory.

Never launches commands or subprocesses, writes files, or certifies a build.
The runner workspace path is reported as an inspection location, not proof that
it is an O3DE engine source checkout.
"""
from __future__ import annotations

import argparse
import json
import platform
import shutil
from pathlib import Path
from typing import Any

PRESET_NAME = "linux-ninja-headless"
REQUIRED_REPO_FILES = ("CMakePresets.json", "scripts/verify_headless_build.sh")
REQUIRED_TOOLS = ("cmake", "ninja", "ctest", "clang", "clang++")
RECOMMENDED_FREE_DISK_BYTES = 100 * 1024**3
UNIMPLEMENTED_GATES = (
    "source/docs-grounded CMake target names and options for AzCore, AzFramework, Atom_RHI.Null, and AzTestRunner",
    "process-tree-contained, reviewed build execution (this preflight launches nothing)",
    "actual configure/build/CTest results, including at least one discovered passing AzCore test",
    "measured configure/build/test metrics from real execution",
    "task-wide LLM benchmark integration and result",
)


def _unique_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _preset_gate(path: Path) -> tuple[str, list[str]]:
    if not path.is_file():
        return "BLOCKED", ["CMakePresets.json is missing"]
    try:
        data = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
    except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
        return "BLOCKED", ["CMakePresets.json is unreadable, invalid JSON, or has duplicate keys"]
    if not isinstance(data, dict) or not isinstance(data.get("configurePresets"), list):
        return "BLOCKED", ["CMakePresets.json has no configurePresets array"]
    matches = [p for p in data["configurePresets"] if isinstance(p, dict) and p.get("name") == PRESET_NAME]
    if len(matches) != 1:
        return "BLOCKED", [f"Expected exactly one configure preset named {PRESET_NAME}"]
    preset = matches[0]
    problems: list[str] = []
    if preset.get("generator") != "Ninja":
        problems.append(f"{PRESET_NAME} generator must be Ninja")
    if not isinstance(preset.get("binaryDir"), str) or not preset["binaryDir"].strip():
        problems.append(f"{PRESET_NAME} must define a non-empty binaryDir")
    return ("BLOCKED", problems) if problems else ("NOT_ESTABLISHED", ["preset structure is present; O3DE semantics remain unverified"])


def evaluate(source_root: str | Path) -> dict[str, Any]:
    """Inventory source/workspace, tools, and disk without executing or writing."""
    candidate = Path(source_root).expanduser()
    try:
        root = candidate.resolve(strict=True)
    except (OSError, RuntimeError):
        root = candidate.absolute()
    is_dir = root.is_dir()
    system_name = platform.system()
    # Required tool discovery is deliberately through shutil.which; it does not
    # execute the tool or establish a usable/compatible toolchain.
    tools = {name: shutil.which(name) for name in REQUIRED_TOOLS}

    gates: list[dict[str, Any]] = []
    gates.append({"id": "platform:linux", "status": "PRESENT" if system_name == "Linux" else "BLOCKED",
                  "detail": f"platform={system_name}"})
    gates.append({"id": "inspection_root", "status": "PRESENT" if is_dir else "BLOCKED",
                  "detail": str(root) if is_dir else "inspection root is not an accessible directory"})
    for rel in REQUIRED_REPO_FILES:
        exists = is_dir and (root / rel).is_file()
        gates.append({"id": f"file:{rel}", "status": "PRESENT" if exists else "BLOCKED",
                      "detail": "regular file present" if exists else "required file missing"})
    if is_dir:
        preset_status, preset_issues = _preset_gate(root / "CMakePresets.json")
    else:
        preset_status, preset_issues = "BLOCKED", ["inspection root unavailable"]
    gates.append({"id": f"preset:{PRESET_NAME}", "status": preset_status,
                  "detail": "; ".join(preset_issues)})
    for name, path in tools.items():
        present = isinstance(path, str) and bool(path)
        gates.append({"id": f"tool:{name}", "status": "PRESENT" if present else "BLOCKED",
                      "detail": f"found at {path}" if present else "executable not found via shutil.which"})

    disk_available_bytes: int | None = None
    disk_note = "available space could not be measured"
    try:
        disk_path = root if is_dir else root.parent
        disk_available_bytes = shutil.disk_usage(disk_path).free
        disk_note = ("recommended free-space level met (advisory only)" if disk_available_bytes >= RECOMMENDED_FREE_DISK_BYTES
                     else "below the 100 GiB free-space recommendation; advisory only, not an absolute gate")
    except OSError:
        pass
    gates.append({"id": "disk_space", "status": "ADVISORY", "detail": disk_note})
    gates.extend({"id": f"unimplemented:{index + 1}", "status": "NOT_ESTABLISHED", "detail": detail}
                 for index, detail in enumerate(UNIMPLEMENTED_GATES))

    blockers = [f"{gate['id']}: {gate['detail']}" for gate in gates
                if gate["status"] in {"BLOCKED", "NOT_ESTABLISHED"}]
    missing_prerequisites = [gate["id"] for gate in gates if gate["status"] == "BLOCKED"]
    unimplemented = [gate["detail"] for gate in gates if gate["id"].startswith("unimplemented:")]
    return {
        "schema_version": "1.1",
        "task_id": "O3DE-TASK-001",
        "preflight_status": "BLOCKED",  # NOT_ESTABLISHED gates always remain blocking.
        "inspection_root": str(root),
        "source_checkout_established": False,
        "scope_note": "Inspected the supplied runner workspace path only; presence here does not establish a complete O3DE source checkout.",
        "blockers": blockers,
        "blocker_summary": blockers,
        "missing_prerequisites": missing_prerequisites,
        "unimplemented_gates": unimplemented,
        "gates": gates,
        "disk": {
            "available_bytes": disk_available_bytes,
            "available_gib": round(disk_available_bytes / 1024**3, 3) if disk_available_bytes is not None else None,
            "recommended_free_bytes": RECOMMENDED_FREE_DISK_BYTES,
            "recommendation_is_absolute_gate": False,
            "note": disk_note,
        },
        "execution_performed": False,
        "build_result": "NOT_RUN",
        "ctest_result": "NOT_RUN",
        "metrics_written": False,
        "completion_eligible": False,
        "notes": [
            "This is inventory only; present prerequisites are not build evidence.",
            "Tools were located with shutil.which; their versions, functionality, and compatibility were not tested.",
            "No commands or subprocesses ran, no files were written, and no queue/STATE data was changed.",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", required=True, help="path to inspect; must not be assumed to be a complete O3DE checkout")
    args = parser.parse_args()
    report = evaluate(args.source_root)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 2  # Preflight cannot pass or make completion eligible.


if __name__ == "__main__":
    raise SystemExit(main())
