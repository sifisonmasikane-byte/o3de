#!/usr/bin/env python3
"""Fail-closed bounded Task 001 runner; never commits or pushes."""
from __future__ import annotations
import argparse, json, os, re, sys, time
from pathlib import Path
from test_task001_build import (GateError, PINNED_SHA, preflight, disk_gib, write_overlay, run_stage,
    resolve_targets, target_names, select_azcore_ctest_names, assert_ctest_passed)

SAFE_EXCEPTION_NAMES = {"GateError", "NameError", "ImportError", "ModuleNotFoundError",
    "AttributeError", "TypeError", "ValueError", "OSError", "TimeoutExpired"}

def report_cli_exception(exc):
    """Emit a useful GitHub annotation without printing exception text or secrets."""
    kind = type(exc).__name__
    safe_kind = kind if kind in SAFE_EXCEPTION_NAMES else "UnexpectedError"
    message = f"runner CLI startup failed; exception={safe_kind}; details redacted"
    print(f"::error title=Task001 runner startup::{message}", file=sys.stderr)
    print(json.dumps({"outcome": "FAIL", "diagnostic": message}), file=sys.stderr)
    return 2

def run_build(source, workspace, build, thirdparty, expected_sha, report, logs):
    result = {"candidate": "O3DE Task 001 headless build", "source_sha": expected_sha,
      "outcome": "NOT_RUN", "stages": {},
      "llm_benchmark": {"status": "BLOCKED_NOT_CONFIGURED", "executed": False,
        "reason": "separate benchmark; no LLM provider/model/credentials configured"}}
    try:
        result["runner_preflight"] = preflight(source, workspace, expected_sha)
        if build.exists() or build.is_symlink():
            raise GateError("build directory already exists; refusing stale state")
        if thirdparty.is_symlink() or (thirdparty.exists() and not thirdparty.is_dir()):
            raise GateError("third-party path must be a real directory")
        build.mkdir(parents=True)
        # Preserve the fresh per-job third-party directory populated by the pinned get_python.sh.
        thirdparty.mkdir(parents=True, exist_ok=True)
        # Use a strict environment allowlist: no inherited GitHub, proxy, cloud, or user credentials.
        env = {key: os.environ[key] for key in
               ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SHELL", "USER", "LOGNAME")
               if key in os.environ}
        env["LY_PACKAGE_SERVER_URLS"] = "https://prod.packages.o3debinaries.org;https://dev.packages.o3debinaries.org"
        env["O3DE_TASK001_BUILD_DIR"] = str(build.resolve())
        env["O3DE_TASK001_THIRDPARTY_DIR"] = str(thirdparty.resolve())
        env.update({"DISPLAY": "", "WAYLAND_DISPLAY": "", "QT_QPA_PLATFORM": "offscreen"})
        result["temporary_preset_overlay"] = str(write_overlay(source))
        run_stage("configure", ["cmake", "--preset", "linux-ninja-headless"], source, env, 420, logs, result["stages"])
        if disk_gib(workspace) < 8:
            raise GateError("less than 8 GiB remain after configure; stop before compilation")
        inventory = run_stage("target_inventory", ["ninja", "-C", str(build), "-t", "targets", "all"],
                              source, env, 60, logs, result["stages"])
        targets = resolve_targets(target_names(inventory))
        result["resolved_targets"] = targets
        run_stage("build", ["cmake", "--build", str(build), "--config", "profile",
                    "--parallel", "2", "--target", *targets], source, env, 1200, logs, result["stages"])
        if disk_gib(workspace) < 8:
            raise GateError("less than 8 GiB remain after compilation; stop before CTest")
        listing = run_stage("ctest_inventory", ["ctest", "--test-dir", str(build), "-C", "profile",
                    "--show-only=json-v1"], source, env, 60, logs, result["stages"])
        try:
            tests = json.loads(listing).get("tests", [])
        except (json.JSONDecodeError, AttributeError) as exc:
            raise GateError("cannot parse CTest JSON inventory") from exc
        names = select_azcore_ctest_names(tests)
        result["selected_azcore_ctest_names"] = names
        pattern = "^" + "$|^".join(re.escape(name) for name in names) + "$"
        test_output = run_stage("ctest", ["ctest", "--test-dir", str(build), "-C", "profile",
                    "--output-on-failure", "--no-tests=error", "-R", pattern], source, env, 240, logs, result["stages"])
        result["azcore_test_count"] = assert_ctest_passed(test_output, 0)
        result["outcome"] = "PASS"
    except Exception as exc:
        result["outcome"] = "BLOCKED" if isinstance(exc, GateError) and not result["stages"] else "FAIL"
        raw_kind = type(exc).__name__
        safe_kind = raw_kind if raw_kind in SAFE_EXCEPTION_NAMES else "UnexpectedError"
        if result["stages"]:
            last_stage = next(reversed(result["stages"]))
            stage = result["stages"][last_stage]
            code = f"stage={last_stage}; status={stage.get('status', 'UNKNOWN')}"
            if "exit_code" in stage:
                code += f"; exit={stage['exit_code']}"
        else:
            code = "stage=preflight"
        result["blocker"] = f"{code}; exception={safe_kind}; details redacted"
        result["diagnostic"] = result["blocker"]
        print(f"::error title=Task001 bounded attempt::{result['blocker']}", file=sys.stderr)
    finally:
        result["final_free_gib"] = round(disk_gib(workspace), 2)
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0 if result["outcome"] == "PASS" else 2

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="command", required=True)
    p = subs.add_parser("preflight", help="bounded local capacity/source/tool check; does not configure")
    p.add_argument("--source", type=Path, required=True)
    p.add_argument("--workspace", type=Path, required=True)
    p.add_argument("--expected-sha", default=PINNED_SHA)
    p.add_argument("--report", type=Path, required=True)
    b = subs.add_parser("build", help="configure, build pinned targets and run nonzero AzCore CTest")
    for arg in ("source", "workspace", "build-dir", "thirdparty-dir", "report", "logs"):
        b.add_argument("--" + arg, type=Path, required=True)
    b.add_argument("--expected-sha", default=PINNED_SHA)
    a = parser.parse_args(argv)
    try:
        if a.command == "preflight":
            facts = preflight(a.source, a.workspace, a.expected_sha)
            result = {"outcome": "PREFLIGHT_READY_NOT_BUILT", **facts,
                      "llm_benchmark": "NOT_CONFIGURED / NOT RUN"}
            rc = 0
        else:
            return run_build(a.source, a.workspace, a.build_dir, a.thirdparty_dir,
                             a.expected_sha, a.report, a.logs)
    except Exception as exc:
        raw_kind = type(exc).__name__
        safe_kind = raw_kind if raw_kind in SAFE_EXCEPTION_NAMES else "UnexpectedError"
        diagnostic = f"stage=preflight; exception={safe_kind}; details redacted"
        print(f"::error title=Task001 preflight::{diagnostic}", file=sys.stderr)
        result = {"outcome": "BLOCKED", "blocker": diagnostic,
                  "diagnostic": diagnostic, "llm_benchmark": "NOT CONFIGURED / NOT RUN"}
        rc = 2

    a.report.parent.mkdir(parents=True, exist_ok=True)
    a.report.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(result, indent=2, sort_keys=True))
    return rc

def cli_entry():
    try:
        return main()
    except SystemExit:
        raise
    except Exception as exc:
        return report_cli_exception(exc)

if __name__ == "__main__":
    raise SystemExit(cli_entry())
