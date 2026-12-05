"""Phase 1 test runner & parser for backend (Q-01, Q-03..Q-07) and recorder (Q-02).

Runs against a clean worktree of origin/main without modifying application code.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
VENV_PY = ROOT / "backend" / "venv" / "Scripts" / "python.exe"

CRITICAL_MODULE_MAP: dict[str, list[str]] = {
    "authentication_jwt": ["app/api/auth.py", "app/services/jwt_verifier.py"],
    "dispatch_and_capacity": [
        "app/services/bot_dispatch.py",
        "app/services/bot_registry.py",
        "app/services/bot_service.py",
    ],
    "rate_limiter": ["app/services/rate_limit.py"],
    "scheduler": ["app/services/scheduler.py", "app/services/watchdog.py"],
    "webhooks": ["app/api/webhooks.py"],
    "billing": [
        "app/api/billing.py",
        "app/billing/plans.py",
        "app/billing/quota.py",
        "app/billing/razorpay_client.py",
        "app/billing/service.py",
    ],
    "tenant_isolation": [
        "app/api/meetings.py",
        "app/api/chat.py",
        "app/api/ask.py",
        "app/rag/tools.py",
        "app/ask_ai/tools/common.py",
        "app/ask_ai/tools/meetings.py",
        "app/ask_ai/tools/search.py",
        "app/ask_ai/agent/history.py",
    ],
}


def _no_proxy_env(base_env: dict[str, str], *, enable_no_proxy: bool) -> dict[str, str]:
    env = dict(base_env)
    if enable_no_proxy:
        cur = env.get("NO_PROXY") or env.get("no_proxy") or ""
        parts = [p.strip() for p in cur.split(",") if p.strip()]
        for item in ("127.0.0.1", "localhost", "::1"):
            if item not in parts:
                parts.append(item)
        merged = ",".join(parts)
        env["NO_PROXY"] = merged
        env["no_proxy"] = merged
    else:
        env.pop("NO_PROXY", None)
        env.pop("no_proxy", None)
    return env


def _parse_junit(xml_path: Path) -> dict[str, Any]:
    tree = ET.parse(xml_path)
    root = tree.getroot()
    suites = root.findall(".//testsuite") if root.tag != "testsuite" else [root]
    total = errors = failures = skipped = 0
    wall_time = 0.0
    outcomes: dict[str, str] = {}
    timings: list[dict[str, Any]] = []

    for s in suites:
        total += int(s.attrib.get("tests", 0))
        errors += int(s.attrib.get("errors", 0))
        failures += int(s.attrib.get("failures", 0))
        skipped += int(s.attrib.get("skipped", 0))
        wall_time += float(s.attrib.get("time", 0.0))
        for tc in s.findall("testcase"):
            classname = tc.attrib.get("classname", "")
            name = tc.attrib.get("name", "")
            tid = f"{classname}::{name}" if classname else name
            t_sec = float(tc.attrib.get("time", 0.0))
            timings.append({"test_id": tid, "duration_s": t_sec})
            if tc.find("failure") is not None:
                outcomes[tid] = "failed"
            elif tc.find("error") is not None:
                outcomes[tid] = "error"
            elif tc.find("skipped") is not None:
                outcomes[tid] = "skipped"
            else:
                outcomes[tid] = "passed"

    passed = total - errors - failures - skipped
    timings.sort(key=lambda x: x["duration_s"], reverse=True)
    return {
        "collected": total,
        "passed": passed,
        "failed": failures + errors,
        "errors": errors,
        "skipped": skipped,
        "duration_s": round(wall_time, 3),
        "outcomes": outcomes,
        "top20_slowest": timings[:20],
    }


def _parse_cov(cov_path: Path) -> dict[str, Any]:
    raw = json.loads(cov_path.read_text(encoding="utf-8"))
    totals = raw["totals"]
    files_norm: dict[str, dict[str, Any]] = {}
    for fpath, fdata in raw["files"].items():
        norm = fpath.replace("\\", "/")
        s = fdata["summary"]
        files_norm[norm] = {
            "num_statements": s["num_statements"],
            "covered_lines": s["covered_lines"],
            "missing_lines": s["missing_lines"],
            "line_pct": round(float(s["percent_statements_covered"]), 2),
            "num_branches": s["num_branches"],
            "covered_branches": s["covered_branches"],
            "branch_pct": round(float(s["percent_branches_covered"]), 2) if s["num_branches"] else None,
            "combined_pct": round(float(s["percent_covered"]), 2),
        }
    return {
        "totals": {
            "covered_lines": totals["covered_lines"],
            "num_statements": totals["num_statements"],
            "line_pct": round(float(totals["percent_statements_covered"]), 2),
            "covered_branches": totals["covered_branches"],
            "num_branches": totals["num_branches"],
            "branch_pct": round(float(totals["percent_branches_covered"]), 2),
            "combined_pct": round(float(totals["percent_covered"]), 2),
        },
        "files": files_norm,
    }


def run_backend_3x(worktree: Path, out_dir: Path) -> dict[str, Any]:
    backend_wt = worktree / "backend"
    env = _no_proxy_env(os.environ, enable_no_proxy=True)
    env["TEST_DATABASE_URL"] = "postgresql://postgres:testpw@localhost:55432/meetiq_test"
    env["TEST_REDIS_URL"] = "redis://localhost:56379"
    # Ensure coverage SQLite temp file stays inside out_dir, not polluting worktree
    env["COVERAGE_FILE"] = str((out_dir / ".coverage_tmp").resolve())

    runs: list[dict[str, Any]] = []
    for i in (1, 2, 3):
        cov_json = (out_dir / f"backend_run{i}_cov.json").resolve()
        junit_xml = (out_dir / f"backend_run{i}.xml").resolve()
        log_path = (out_dir / f"backend_run{i}.log").resolve()
        cmd = [
            str(VENV_PY),
            "-m",
            "pytest",
            "--cov=app",
            "--cov-branch",
            f"--cov-report=json:{cov_json}",
            "--cov-report=term-missing",
            f"--junitxml={junit_xml}",
            "--durations=20",
        ]
        t0 = time.perf_counter()
        proc = subprocess.run(cmd, cwd=backend_wt, env=env, capture_output=True, text=True, timeout=600)
        wall = round(time.perf_counter() - t0, 3)
        log_path.write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")

        junit = _parse_junit(junit_xml)
        cov = _parse_cov(cov_json)
        runs.append(
            {
                "run": i,
                "exit_code": proc.returncode,
                "wall_seconds": wall,
                "command": " ".join(cmd),
                "junit": {k: v for k, v in junit.items() if k != "outcomes"},
                "coverage_totals": cov["totals"],
                "_outcomes": junit["outcomes"],
                "_files": cov["files"],
            }
        )

    # Q-06: Flake detection across 3 runs
    all_test_ids = sorted(set().union(*(r["_outcomes"].keys() for r in runs)))
    flaky_tests: list[dict[str, Any]] = []
    for tid in all_test_ids:
        seen = [r["_outcomes"].get(tid, "missing") for r in runs]
        if len(set(seen)) > 1:
            flaky_tests.append({"test_id": tid, "outcomes": seen})

    # Q-04: Critical module coverage from run 1 (and note consistency)
    run1_files = runs[0]["_files"]
    critical: dict[str, Any] = {}
    for area, paths in CRITICAL_MODULE_MAP.items():
        critical[area] = {}
        for mod in paths:
            critical[area][mod] = run1_files.get(mod)

    # Q-05: 10 lowest-coverage files (excluding 0-statement __init__.py files)
    non_empty = [
        {"file": f, **metrics}
        for f, metrics in run1_files.items()
        if metrics["num_statements"] > 0
    ]
    lowest_10_by_line = sorted(non_empty, key=lambda x: (x["line_pct"], x["combined_pct"], x["file"]))[:10]

    # Strip heavy internal maps before serialising
    for r in runs:
        r.pop("_outcomes", None)
        r.pop("_files", None)

    cov_tmp = out_dir / ".coverage_tmp"
    if cov_tmp.exists():
        cov_tmp.unlink()

    return {
        "runs": runs,
        "q06_flake_analysis": {
            "total_unique_tests": len(all_test_ids),
            "flaky_count": len(flaky_tests),
            "flake_rate": round(len(flaky_tests) / len(all_test_ids), 6) if all_test_ids else 0.0,
            "flaky_tests": flaky_tests,
        },
        "q04_critical_modules_run1": critical,
        "q05_lowest_10_files_run1": lowest_10_by_line,
    }


def _parse_tap(txt: str) -> dict[str, Any]:
    def _n(pat: str) -> int | None:
        m = re.search(pat, txt)
        return int(m.group(1)) if m else None

    m_dur = re.search(r"#\s*duration_ms\s+([0-9.]+)", txt)
    failing_names = re.findall(r"^not ok \d+ - (.+)$", txt, re.MULTILINE)
    return {
        "tests": _n(r"#\s*tests\s+(\d+)"),
        "passed": _n(r"#\s*pass\s+(\d+)"),
        "failed": _n(r"#\s*fail\s+(\d+)"),
        "skipped": _n(r"#\s*skipped\s+(\d+)"),
        "duration_ms": float(m_dur.group(1)) if m_dur else None,
        "failing_tests": failing_names,
    }


def run_recorder_3x_plus_proxy(worktree: Path, out_dir: Path) -> dict[str, Any]:
    bot_wt = worktree / "meeting-bot"
    runs_noproxy: list[dict[str, Any]] = []
    env_clean = _no_proxy_env(os.environ, enable_no_proxy=True)

    for i in (1, 2, 3):
        log_path = out_dir / f"recorder_run{i}_noproxy.log"
        t0 = time.perf_counter()
        proc = subprocess.run(["node", "--test"], cwd=bot_wt, env=env_clean, capture_output=True, text=True, timeout=180)
        wall = round(time.perf_counter() - t0, 3)
        combined = proc.stdout + "\n" + proc.stderr
        log_path.write_text(combined, encoding="utf-8")
        runs_noproxy.append(
            {
                "run": i,
                "exit_code": proc.returncode,
                "wall_seconds": wall,
                "log_file": log_path.name,
                **_parse_tap(combined),
            }
        )

    # Extra run without NO_PROXY (as shell HTTP_PROXY stands)
    env_proxy = _no_proxy_env(os.environ, enable_no_proxy=False)
    proxy_log = out_dir / "recorder_run_with_shell_proxy.log"
    t0 = time.perf_counter()
    proc_p = subprocess.run(["node", "--test"], cwd=bot_wt, env=env_proxy, capture_output=True, text=True, timeout=180)
    wall_p = round(time.perf_counter() - t0, 3)
    combined_p = proc_p.stdout + "\n" + proc_p.stderr
    proxy_log.write_text(combined_p, encoding="utf-8")

    return {
        "runs_with_no_proxy": runs_noproxy,
        "run_without_no_proxy": {
            "exit_code": proc_p.returncode,
            "wall_seconds": wall_p,
            "log_file": proxy_log.name,
            "http_proxy_was_set": bool(env_proxy.get("HTTP_PROXY") or env_proxy.get("http_proxy")),
            **_parse_tap(combined_p),
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 1 backend & recorder test suites 3x.")
    parser.add_argument("--worktree", required=True, help="Path to clean origin/main git worktree")
    parser.add_argument("--out-dir", required=True, help="Phase 1 run directory")
    args = parser.parse_args()

    worktree = Path(args.worktree)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    print("Running B2: Backend pytest 3x on clean origin/main worktree...")
    backend_summary = run_backend_3x(worktree, out_dir)
    (out_dir / "b2_backend_tests_summary.json").write_text(
        json.dumps(backend_summary, indent=2) + "\n", encoding="utf-8"
    )
    print("B2 complete:", [(r["run"], r["junit"]["passed"], r["junit"]["failed"], r["junit"]["skipped"], r["wall_seconds"]) for r in backend_summary["runs"]])

    print("Running B3: Recorder node --test 3x (NO_PROXY) + 1x (shell proxy)...")
    recorder_summary = run_recorder_3x_plus_proxy(worktree, out_dir)
    (out_dir / "b3_recorder_tests_summary.json").write_text(
        json.dumps(recorder_summary, indent=2) + "\n", encoding="utf-8"
    )
    print("B3 complete:", [(r["run"], r["passed"], r["failed"], r["skipped"]) for r in recorder_summary["runs_with_no_proxy"]])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
