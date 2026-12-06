"""Run MeetIQ backend (Python 3.12 container & local Python) and recorder test suites.

Uses throwaway pgvector:pg18 and redis:7-alpine containers attached to
meeting-recorder-bot_meeting-net (and published on 127.0.0.1:55432 / 56379),
so neither real Supabase nor shared compose Redis is ever touched.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import psycopg

DEFAULT_WORKTREE = Path(r"E:\meeting-recorder-bot")
PG_CONTAINER = "meetiq-fixpass-pg"
REDIS_CONTAINER = "meetiq-fixpass-redis"
DOCKER_NET = "meeting-recorder-bot_meeting-net"
HOST_PG_PORT = 55432
HOST_REDIS_PORT = 56379


def _run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, **kwargs)


def start_throwaway_dbs() -> None:
    subprocess.run(["docker", "rm", "-f", PG_CONTAINER, REDIS_CONTAINER], capture_output=True, text=True)
    _run(
        [
            "docker", "run", "-d", "--name", PG_CONTAINER,
            "--network", DOCKER_NET,
            "-e", "POSTGRES_USER=postgres",
            "-e", "POSTGRES_PASSWORD=testpw",
            "-e", "POSTGRES_DB=meetiq_test",
            "-p", f"127.0.0.1:{HOST_PG_PORT}:5432",
            "pgvector/pgvector:pg18",
        ],
        check=True,
    )
    _run(
        [
            "docker", "run", "-d", "--name", REDIS_CONTAINER,
            "--network", DOCKER_NET,
            "-p", f"127.0.0.1:{HOST_REDIS_PORT}:6379",
            "redis:7-alpine",
        ],
        check=True,
    )

    dsn = f"postgresql://postgres:testpw@127.0.0.1:{HOST_PG_PORT}/meetiq_test"
    for _ in range(40):
        try:
            with psycopg.connect(dsn, connect_timeout=3) as conn, conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
                conn.commit()
                return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("Throwaway Postgres did not become ready")


def stop_throwaway_dbs() -> None:
    subprocess.run(["docker", "rm", "-f", PG_CONTAINER, REDIS_CONTAINER], capture_output=True, text=True)


def _parse_junit(xml_path: Path) -> dict[str, Any]:
    tree = ET.parse(xml_path)
    root = tree.getroot()
    suites = root.findall(".//testsuite") if root.tag != "testsuite" else [root]
    total = errors = failures = skipped = 0
    wall = 0.0
    for s in suites:
        total += int(s.attrib.get("tests", 0))
        errors += int(s.attrib.get("errors", 0))
        failures += int(s.attrib.get("failures", 0))
        skipped += int(s.attrib.get("skipped", 0))
        wall += float(s.attrib.get("time", 0.0))
    return {
        "collected": total,
        "passed": total - errors - failures - skipped,
        "failed": failures + errors,
        "errors": errors,
        "skipped": skipped,
        "duration_s": round(wall, 3),
    }


def _parse_cov(cov_path: Path) -> dict[str, Any]:
    raw = json.loads(cov_path.read_text(encoding="utf-8"))
    t = raw["totals"]
    return {
        "covered_lines": t["covered_lines"],
        "num_statements": t["num_statements"],
        "line_pct": round(float(t["percent_statements_covered"]), 2),
        "covered_branches": t["covered_branches"],
        "num_branches": t["num_branches"],
        "branch_pct": round(float(t["percent_branches_covered"]), 2),
        "combined_pct": round(float(t["percent_covered"]), 2),
    }


def run_backend_local(worktree: Path, out_dir: Path, runs: int) -> list[dict[str, Any]]:
    py = worktree / "backend" / "venv" / "Scripts" / "python.exe"
    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    env["TEST_DATABASE_URL"] = f"postgresql://postgres:testpw@127.0.0.1:{HOST_PG_PORT}/meetiq_test"
    env["TEST_REDIS_URL"] = f"redis://127.0.0.1:{HOST_REDIS_PORT}"
    env["COVERAGE_FILE"] = str((out_dir / ".cov_local").resolve())

    results = []
    for i in range(1, runs + 1):
        cov_json = (out_dir / f"backend_local_run{i}_cov.json").resolve()
        junit_xml = (out_dir / f"backend_local_run{i}.xml").resolve()
        log_path = (out_dir / f"backend_local_run{i}.log").resolve()
        t0 = time.perf_counter()
        proc = subprocess.run(
            [
                str(py), "-m", "pytest",
                "--cov=app", "--cov-branch",
                f"--cov-report=json:{cov_json}",
                f"--junitxml={junit_xml}",
                "-q",
            ],
            cwd=worktree / "backend",
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        )
        wall = round(time.perf_counter() - t0, 3)
        log_path.write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")
        results.append({
            "run": i,
            "runtime": f"local-python ({sys.version.split()[0]})",
            "exit_code": proc.returncode,
            "wall_seconds": wall,
            "junit": _parse_junit(junit_xml),
            "coverage": _parse_cov(cov_json),
        })
    return results


def run_backend_container_py312(worktree: Path, out_dir: Path, runs: int) -> list[dict[str, Any]]:
    results = []
    # Cached 2026-09-22 container image lacks pytest-cov (in newer requirements-dev.txt),
    # so clear addopts (-o addopts=) to run full suite on Python 3.12; local backend/venv computes coverage.
    for i in range(1, runs + 1):
        junit_xml = (out_dir / f"backend_py312_run{i}.xml").resolve()
        log_path = (out_dir / f"backend_py312_run{i}.log").resolve()
        t0 = time.perf_counter()
        proc = subprocess.run(
            [
                "docker", "compose", "exec", "-T",
                "backend",
                "env", "-i",
                "PATH=/usr/local/bin:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin",
                "NO_PROXY=127.0.0.1,localhost,::1",
                f"TEST_DATABASE_URL=postgresql://postgres:testpw@{PG_CONTAINER}:5432/meetiq_test",
                f"TEST_REDIS_URL=redis://{REDIS_CONTAINER}:6379",
                "python", "-m", "pytest",
                "-o", "addopts=",
                "--junitxml=/tmp/junit_py312.xml",
                "-q",
            ],
            cwd=worktree,
            capture_output=True,
            text=True,
            timeout=600,
        )
        wall = round(time.perf_counter() - t0, 3)
        log_path.write_text(proc.stdout + "\n" + proc.stderr, encoding="utf-8")
        subprocess.run(["docker", "compose", "cp", "backend:/tmp/junit_py312.xml", str(junit_xml)], cwd=worktree, check=True)
        results.append({
            "run": i,
            "runtime": "container-python-3.12",
            "exit_code": proc.returncode,
            "wall_seconds": wall,
            "junit": _parse_junit(junit_xml),
            "coverage": None,
            "note": "Cached backend container image (2026-09-22) omits pytest-cov; ran with -o addopts=",
        })
    return results


def run_recorder(worktree: Path, out_dir: Path, runs: int) -> list[dict[str, Any]]:
    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    results = []
    for i in range(1, runs + 1):
        log_path = (out_dir / f"recorder_run{i}.log").resolve()
        t0 = time.perf_counter()
        proc = subprocess.run(
            ["node", "--test"],
            cwd=worktree / "meeting-bot",
            env=env,
            capture_output=True,
            text=True,
            timeout=240,
        )
        wall = round(time.perf_counter() - t0, 3)
        txt = proc.stdout + "\n" + proc.stderr
        log_path.write_text(txt, encoding="utf-8")
        m_tests = re.search(r"tests\s+(\d+)", txt)
        m_pass = re.search(r"pass\s+(\d+)", txt)
        m_fail = re.search(r"fail\s+(\d+)", txt)
        m_skip = re.search(r"skipped\s+(\d+)", txt)
        results.append({
            "run": i,
            "exit_code": proc.returncode,
            "wall_seconds": wall,
            "tests": int(m_tests.group(1)) if m_tests else None,
            "passed": int(m_pass.group(1)) if m_pass else None,
            "failed": int(m_fail.group(1)) if m_fail else None,
            "skipped": int(m_skip.group(1)) if m_skip else None,
        })
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description="Run backend (Py3.12 container + local) and recorder test suites.")
    parser.add_argument("--worktree", default=str(DEFAULT_WORKTREE))
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--runs", type=int, default=3)
    parser.add_argument("--keep-dbs", action="store_true")
    parser.add_argument("--label", default="after")
    args = parser.parse_args()

    wt = Path(args.worktree)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    start_throwaway_dbs()
    try:
        be_py312 = run_backend_container_py312(wt, out_dir, args.runs)
        be_local = run_backend_local(wt, out_dir, args.runs)
    finally:
        if not args.keep_dbs:
            stop_throwaway_dbs()

    rec = run_recorder(wt, out_dir, args.runs)
    summary = {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "label": args.label,
        "git_sha": _run(["git", "rev-parse", "HEAD"], cwd=wt).stdout.strip(),
        "backend_container_py312": be_py312,
        "backend_local": be_local,
        "recorder_node": rec,
    }
    (out_dir / f"suites_{args.label}.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
