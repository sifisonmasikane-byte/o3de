"""Fail-closed Task 001 policy helpers shared by the runner."""
from __future__ import annotations

import os
from typing import Any, Callable

from scripts import o3de_queue as queue
from scripts import o3de_task001_preflight as task001_preflight

TASK_001_ID = "O3DE-TASK-001"
TASK_001_ACTION = "task_001_headless_build_baseline"
TASK_001_UNIMPLEMENTED_GATES = (
    "Linux headless CMake configure",
    "required-target build",
    "nonzero discovered and passing AzCore CTest",
    "configure/build/test metrics JSON",
    "task-wide LLM benchmark (integration NOT CONFIGURED)",
)

def _validate_queue_state(root: str, task_id: str) -> tuple[bool, str]:
    """Read-only deterministic smoke action for non-objective test IDs only."""
    state = queue.read_state(root)
    claim = state.get(queue.CLAIM_FIELD)
    valid = (state.get("active_task") == task_id and state.get("queued_tasks", [None])[0] == task_id
             and isinstance(claim, dict) and claim.get("task_id") == task_id
             and task_id not in state.get("completed_tasks", []))
    return (True, "queue state valid") if valid else (False, "queue state validation failed")


def _task_001_preflight_report(root: str | os.PathLike[str]) -> dict[str, Any]:
    """Return live read-only inventory; an error remains explicitly blocked."""
    try:
        return task001_preflight.evaluate(root)
    except Exception as exc:
        # Do not turn diagnostic failure into a pass or write a report artifact.
        return {
            "task_id": TASK_001_ID,
            "preflight_status": "BLOCKED",
            "inspection_root": str(root),
            "scope_note": "Preflight failed; no source checkout or build result established.",
            "blockers": [f"preflight evaluation failed: {type(exc).__name__}"],
            "blocker_summary": [f"preflight evaluation failed: {type(exc).__name__}"],
            "missing_prerequisites": ["preflight evaluation failed"],
            "unimplemented_gates": list(TASK_001_UNIMPLEMENTED_GATES),
            "execution_performed": False,
            "build_result": "NOT_RUN",
            "ctest_result": "NOT_RUN",
            "metrics_written": False,
            "completion_eligible": False,
        }


def _task_001_block_reason(report: dict[str, Any] | None = None) -> str:
    report = report or {}
    missing = report.get("missing_prerequisites", [])
    unimplemented = report.get("unimplemented_gates", [])
    summary = "; ".join(missing) if missing else "none observed by inventory"
    pending = "; ".join(unimplemented) if unimplemented else "source-grounded build, tests, metrics, and benchmark remain unverified"
    legacy_gates = "; ".join(f"{gate}: NOT IMPLEMENTED/VERIFIED" for gate in TASK_001_UNIMPLEMENTED_GATES)
    return (f"Task 001 blocked. Missing prerequisites: {summary}. Unimplemented gates: {pending}. "
            f"Task acceptance gates: {legacy_gates}. No commands ran; no metrics were written.")


def execute_task_001(
    root: str, task_id: str,
    validate_queue_state: Callable[[str, str], tuple[bool, str]],
    preflight_report: Callable[[str | os.PathLike[str]], dict[str, Any]],
    block_reason: Callable[[dict[str, Any] | None], str],
) -> tuple[str, str]:
    if task_id != TASK_001_ID:
        return ("uncertain", "Task 001 action rejects any task ID except O3DE-TASK-001")
    try:
        valid, _message = validate_queue_state(root, task_id)
    except Exception:
        return ("uncertain", "Task 001 queue claim could not be verified; claim retained")
    if not valid:
        return ("uncertain", "Task 001 requires its active queue claim; no work or state change performed")
    report = preflight_report(root)
    return ("uncertain", block_reason(report) + " Claim retained for reconciliation.")
