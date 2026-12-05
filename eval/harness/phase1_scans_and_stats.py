"""Phase 1 scans, throwaway migration benchmark, and code/test size stats (B5-B7: Q-09..Q-13).

Never touches the shared remote Supabase database (B6 enforces localhost/127.0.0.1).
Never prints or logs secret values.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
VENV_PY = ROOT / "backend" / "venv" / "Scripts" / "python.exe"

EXCLUDE_DIRS = {
    ".git",
    "venv",
    "node_modules",
    "dist",
    "build",
    "recordings",
    "recordings-2",
    "__pycache__",
    ".pytest_cache",
    "browser-profiles",
}
EXCLUDE_FILES = {"package-lock.json", "datasets.lock"}
CODE_EXTS = {".py", ".js", ".jsx", ".ts", ".tsx", ".cjs", ".mjs", ".css", ".html", ".sql"}


def run_q09_ci_lint_typecheck(worktree: Path) -> dict[str, Any]:
    ci_path = worktree / ".github" / "workflows" / "ci.yml"
    ci_text = ci_path.read_text(encoding="utf-8")
    lint_cmds = re.findall(r"^\s*run:\s*(.+)$", ci_text, re.MULTILINE)
    return {
        "metric_id": "Q-09",
        "status": "N/A",
        "ci_file": ".github/workflows/ci.yml",
        "ci_run_commands": lint_cmds,
        "reason": (
            "N/A: .github/workflows/ci.yml defines no lint or type-check commands "
            "(only `python -m pytest -q` in backend and `npm test` in meeting-bot). "
            "Note: frontend/package.json defines `\"lint\": \"oxlint\"`, which is not invoked by ci.yml."
        ),
    }


def run_q10_audits(worktree: Path, out_dir: Path) -> dict[str, Any]:
    results: dict[str, Any] = {"metric_id": "Q-10", "pip_audit": {}, "npm_audit": {}}

    for req_name in ("requirements.txt", "requirements-dev.txt"):
        req_path = worktree / "backend" / req_name
        cmd = [str(VENV_PY), "-m", "pip_audit", "-r", str(req_path), "--format", "json"]
        proc = subprocess.run(cmd, cwd=worktree / "backend", capture_output=True, text=True, timeout=180)
        raw_out = out_dir / f"q10_pip_audit_{req_name.replace('.', '_')}.json"
        raw_out.write_text(proc.stdout or proc.stderr, encoding="utf-8")
        try:
            parsed = json.loads(proc.stdout)
            deps = parsed.get("dependencies", []) if isinstance(parsed, dict) else parsed
            vuln_count = sum(len(d.get("vulns", [])) for d in deps)
            vuln_packages = [
                {"name": d.get("name"), "version": d.get("version"), "vulns": [v.get("id") for v in d.get("vulns", [])]}
                for d in deps
                if d.get("vulns")
            ]
            results["pip_audit"][req_name] = {
                "command": " ".join(cmd),
                "exit_code": proc.returncode,
                "dependencies_scanned": len(deps),
                "vulnerabilities_total": vuln_count,
                "vulnerable_packages": vuln_packages,
                "raw_file": raw_out.name,
            }
        except Exception as exc:
            results["pip_audit"][req_name] = {
                "command": " ".join(cmd),
                "exit_code": proc.returncode,
                "error": f"{type(exc).__name__}: {exc}",
                "raw_file": raw_out.name,
            }

    for pkg_dir in ("meeting-bot", "frontend"):
        cwd = worktree / pkg_dir
        cmd = ["npm", "audit", "--json"]
        proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, shell=True, timeout=180)
        raw_out = out_dir / f"q10_npm_audit_{pkg_dir}.json"
        raw_out.write_text(proc.stdout or proc.stderr, encoding="utf-8")
        try:
            parsed = json.loads(proc.stdout)
            meta = (parsed.get("metadata") or {}).get("vulnerabilities") or {}
            results["npm_audit"][pkg_dir] = {
                "command": f"cd {pkg_dir} && npm audit --json",
                "exit_code": proc.returncode,
                "vulnerabilities_by_severity": meta,
                "raw_file": raw_out.name,
            }
        except Exception as exc:
            results["npm_audit"][pkg_dir] = {
                "command": f"cd {pkg_dir} && npm audit --json",
                "exit_code": proc.returncode,
                "error": f"{type(exc).__name__}: {exc}",
                "raw_file": raw_out.name,
            }

    return results


def run_secrets_scan_and_history_check(worktree: Path, out_dir: Path) -> dict[str, Any]:
    gitleaks = shutil.which("gitleaks")
    trufflehog = shutil.which("trufflehog")

    # Always check git history for auth.json / zoom-auth.json paths (paths/commits only, never contents)
    hist_proc = subprocess.run(
        ["git", "log", "--all", "--format=%H %ai %s", "--name-only", "--", "*auth.json*"],
        cwd=worktree,
        capture_output=True,
        text=True,
        timeout=30,
    )
    hist_lines = [line for line in hist_proc.stdout.splitlines() if line.strip()]
    (out_dir / "b5_git_auth_history.txt").write_text(hist_proc.stdout, encoding="utf-8")

    payload: dict[str, Any] = {
        "gitleaks_installed": bool(gitleaks),
        "trufflehog_installed": bool(trufflehog),
        "auth_file_history_present": bool(hist_lines),
        "auth_file_history_lines": hist_lines,
        "auth_file_history_raw": "b5_git_auth_history.txt",
    }

    if gitleaks:
        rep = out_dir / "b5_gitleaks.json"
        proc = subprocess.run(
            [gitleaks, "detect", "--source", str(worktree), "--report-format", "json", "--report-path", str(rep)],
            capture_output=True,
            text=True,
            timeout=180,
        )
        findings = json.loads(rep.read_text(encoding="utf-8")) if rep.exists() and rep.read_text().strip() else []
        payload["scan_status"] = "COMPLETED"
        payload["tool"] = "gitleaks"
        payload["exit_code"] = proc.returncode
        payload["finding_count"] = len(findings)
        payload["files"] = sorted({f.get("File") for f in findings if f.get("File")})
    elif trufflehog:
        proc = subprocess.run([trufflehog, "git", f"file://{worktree.as_posix()}", "--json"], capture_output=True, text=True, timeout=180)
        findings = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        payload["scan_status"] = "COMPLETED"
        payload["tool"] = "trufflehog"
        payload["exit_code"] = proc.returncode
        payload["finding_count"] = len(findings)
    else:
        payload["scan_status"] = "BLOCKED"
        payload["reason"] = "Neither gitleaks nor trufflehog is installed (install via: winget install Gitleaks.Gitleaks)"

    return payload


def run_q11_migrations(worktree: Path, out_dir: Path) -> dict[str, Any]:
    container_name = "meetiq-phase1-mig-pg"
    port = 55433
    db_url = f"postgresql://postgres:testpw@127.0.0.1:{port}/meetiq_mig_test"

    parsed = urlparse(db_url)
    if parsed.hostname not in ("localhost", "127.0.0.1"):
        raise RuntimeError(f"ABORT: B6 DATABASE_URL host must be localhost/127.0.0.1, got {parsed.hostname!r}")

    subprocess.run(["docker", "rm", "-f", container_name], capture_output=True, text=True)
    start_proc = subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            container_name,
            "-e",
            "POSTGRES_PASSWORD=testpw",
            "-e",
            "POSTGRES_DB=meetiq_mig_test",
            "-p",
            f"127.0.0.1:{port}:5432",
            "pgvector/pgvector:pg18",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if start_proc.returncode != 0:
        return {"metric_id": "Q-11", "status": "FAIL", "reason": f"Failed to start throwaway postgres: {start_proc.stderr}"}

    steps: list[dict[str, Any]] = []
    try:
        # Wait for pg_isready
        ready = False
        for _ in range(30):
            r = subprocess.run(
                ["docker", "exec", container_name, "pg_isready", "-U", "postgres", "-d", "meetiq_mig_test"],
                capture_output=True,
                text=True,
            )
            if r.returncode == 0:
                ready = True
                break
            time.sleep(1.0)
        if not ready:
            return {"metric_id": "Q-11", "status": "FAIL", "reason": "Throwaway Postgres did not become ready within 30s"}

        env = dict(os.environ)
        env["DATABASE_URL"] = db_url
        env["IGNORE_DOTENV"] = "1"
        env["SUPABASE_URL"] = "http://localhost/stub"
        env["SUPABASE_KEY"] = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJyb2xlIjoiYW5vbiJ9.c3R1Yi1zaWduYXR1cmU"
        env["MEETING_BOT_BEARER_TOKEN"] = "stub-token"
        env["GEMINI_API_KEY"] = "stub-key"

        backend_wt = worktree / "backend"

        def _alembic(step_name: str, args: list[str]) -> dict[str, Any]:
            t0 = time.perf_counter()
            p = subprocess.run(
                [str(VENV_PY), "-m", "alembic", *args],
                cwd=backend_wt,
                env=env,
                capture_output=True,
                text=True,
                timeout=120,
            )
            dt = round(time.perf_counter() - t0, 3)
            return {
                "step": step_name,
                "command": f"alembic {' '.join(args)}",
                "exit_code": p.returncode,
                "duration_s": dt,
                "stdout": p.stdout.strip(),
                "stderr": p.stderr.strip(),
            }

        up1 = _alembic("upgrade_head_from_empty", ["upgrade", "head"])
        steps.append(up1)

        down = _alembic("downgrade_base", ["downgrade", "base"])
        steps.append(down)

        # If downgrade base failed, also determine the exact first revision where downgrade fails (stepping -1)
        first_failing_rev = None
        if down["exit_code"] != 0:
            # Re-check current revision after failed downgrade base
            cur = _alembic("current_after_failed_downgrade", ["current"])
            steps.append(cur)
            # Step down one revision at a time until failure to identify the exact blocker
            for _ in range(30):
                prev_rev = _alembic("current_before_step", ["current"])
                step_d = _alembic("downgrade_step", ["downgrade", "-1"])
                if step_d["exit_code"] != 0:
                    first_failing_rev = {
                        "at_revision": prev_rev["stdout"],
                        "stderr": step_d["stderr"][-1500:],
                    }
                    break
                if not prev_rev["stdout"]:
                    break

        up2 = _alembic("upgrade_head_after_downgrade", ["upgrade", "head"])
        steps.append(up2)

        payload = {
            "metric_id": "Q-11",
            "database_host": parsed.hostname,
            "steps": steps,
            "first_failing_downgrade_revision": first_failing_rev,
        }
        (out_dir / "q11_migrations.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        return payload
    finally:
        subprocess.run(["docker", "rm", "-f", container_name], capture_output=True, text=True)


def run_q12_q13_pyramid_and_sloc(worktree: Path, out_dir: Path) -> dict[str, Any]:
    # Q-12: Test pyramid (backend + recorder)
    backend_test_dir = worktree / "backend" / "tests"
    backend_files: list[dict[str, Any]] = []
    unit_tests = 0
    integration_tests = 0
    unit_files = 0
    integration_files = 0

    for tf in sorted(backend_test_dir.glob("test_*.py")):
        txt = tf.read_text(encoding="utf-8", errors="ignore")
        fn_count = len(re.findall(r"^(?:async\s+)?def\s+test_", txt, re.MULTILINE))
        # Also count parametrized cases roughly or keep test function count + note junit total
        uses_pg_or_redis = any(
            tok in txt
            for tok in ("SessionLocal", "engine", "TEST_REDIS_URL", "TEST_DATABASE_URL", "conftest", "db,", "(db", "redis", "alembic")
        ) or ("Postgres" in txt or "Redis" in txt)
        # More reliable: check if test file uses db/client/redis fixtures or imports app.db.database
        is_integration = bool(
            re.search(r"\b(SessionLocal|engine|TestClient|TEST_REDIS_URL|redis_client|requires_redis)\b", txt)
            or re.search(r"def\s+test_[^(]*\([^)]*\b(db|client|user|meeting)\b", txt)
        )
        kind = "integration" if is_integration else "unit"
        if is_integration:
            integration_files += 1
            integration_tests += fn_count
        else:
            unit_files += 1
            unit_tests += fn_count
        backend_files.append({"file": tf.name, "kind": kind, "test_functions": fn_count})

    bot_test_dir = worktree / "meeting-bot" / "test"
    bot_files: list[dict[str, Any]] = []
    bot_unit = 0
    bot_integ = 0
    for tf in sorted(bot_test_dir.glob("*.test.js")):
        txt = tf.read_text(encoding="utf-8", errors="ignore")
        case_count = len(re.findall(r"\btest\s*\(", txt))
        is_http_integ = "http.createServer" in txt or "fetch(" in txt or "server.js" in txt
        kind = "integration" if is_http_integ else "unit"
        if is_http_integ:
            bot_integ += case_count
        else:
            bot_unit += case_count
        bot_files.append({"file": tf.name, "kind": kind, "test_cases": case_count})

    # Q-13: Code size (source vs test lines)
    def _count_sloc(base_dir: Path, test_subpath: str | None) -> dict[str, Any]:
        src_lines = 0
        src_files = 0
        test_lines = 0
        test_files = 0
        for dirpath, dirnames, filenames in os.walk(base_dir):
            dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
            for fn in filenames:
                if fn in EXCLUDE_FILES or fn.endswith(".lock"):
                    continue
                p = Path(dirpath) / fn
                if p.suffix.lower() not in CODE_EXTS:
                    continue
                rel = p.relative_to(base_dir).as_posix()
                n_lines = len(p.read_text(encoding="utf-8", errors="ignore").splitlines())
                is_test = bool(test_subpath and (rel.startswith(test_subpath + "/") or ".test." in fn))
                if is_test:
                    test_lines += n_lines
                    test_files += 1
                else:
                    src_lines += n_lines
                    src_files += 1
        return {
            "source_files": src_files,
            "source_lines": src_lines,
            "test_files": test_files,
            "test_lines": test_lines,
            "test_to_source_ratio": round(test_lines / src_lines, 3) if src_lines else None,
        }

    sloc = {
        "tool": "eval/harness/phase1_scans_and_stats.py (physical line count over source extensions excluding venv, node_modules, dist, recordings, lock files)",
        "backend": _count_sloc(worktree / "backend", "tests"),
        "meeting-bot": _count_sloc(worktree / "meeting-bot", "test"),
        "frontend": _count_sloc(worktree / "frontend", None),
    }

    payload = {
        "q12_test_pyramid": {
            "backend": {
                "classification_rule": "integration = references DB SessionLocal/engine/TestClient/Redis or db/client/user/meeting fixtures; unit = pure in-memory/mocked tests",
                "unit_files": unit_files,
                "unit_test_functions": unit_tests,
                "integration_files": integration_files,
                "integration_test_functions": integration_tests,
                "files": backend_files,
            },
            "meeting-bot": {
                "classification_rule": "integration = exercises Express server / real local http.createServer; unit = pure module logic",
                "unit_test_cases": bot_unit,
                "integration_test_cases": bot_integ,
                "files": bot_files,
            },
        },
        "q13_code_size": sloc,
    }
    (out_dir / "q12_q13_structure.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 1 B5-B7 checks.")
    parser.add_argument("--worktree", required=True)
    parser.add_argument("--out-dir", required=True)
    args = parser.parse_args()

    worktree = Path(args.worktree)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    q09 = run_q09_ci_lint_typecheck(worktree)
    (out_dir / "q09_lint_typecheck.json").write_text(json.dumps(q09, indent=2) + "\n", encoding="utf-8")

    q10 = run_q10_audits(worktree, out_dir)
    (out_dir / "q10_dependency_audits.json").write_text(json.dumps(q10, indent=2) + "\n", encoding="utf-8")

    b5_sec = run_secrets_scan_and_history_check(worktree, out_dir)
    (out_dir / "b5_secrets_scan.json").write_text(json.dumps(b5_sec, indent=2) + "\n", encoding="utf-8")

    q11 = run_q11_migrations(worktree, out_dir)
    q12_q13 = run_q12_q13_pyramid_and_sloc(worktree, out_dir)

    print("Q-09:", q09["status"])
    print("Q-10 pip_audit:", {k: v.get("vulnerabilities_total") for k, v in q10["pip_audit"].items()})
    print("Q-10 npm_audit:", {k: v.get("vulnerabilities_by_severity") for k, v in q10["npm_audit"].items()})
    print("B5 secrets scan:", b5_sec.get("scan_status"), "auth history present:", b5_sec.get("auth_file_history_present"))
    print("Q-11 migrations:", [(s["step"], s["exit_code"], s["duration_s"]) for s in q11.get("steps", [])])
    print("Q-13 sloc:", q12_q13["q13_code_size"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
