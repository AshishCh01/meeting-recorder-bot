"""Pre-flight verification script for MeetIQ Phase 0 (step 3).

Checks environment readiness and writes structured results (PASS / FAIL / BLOCKED)
without ever printing or storing secrets, keys, tokens, or passwords.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"
VENV_PY = BACKEND_DIR / "venv" / "Scripts" / "python.exe"
EVAL_VENV_PY = ROOT / "eval" / ".venv" / "Scripts" / "python.exe"

EXPECTED_SERVICES = [
    "backend",
    "redis",
    "worker",
    "meeting-bot",
    "meeting-bot-2",
    "frontend",
]


def _run(cmd: list[str], cwd: Optional[Path] = None, timeout: int = 30) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd or ROOT,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout.strip(), proc.stderr.strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def _read_dotenv_masked(path: Path) -> dict[str, bool]:
    """Return {KEY: is_non_empty} without retaining secret values."""
    out: dict[str, bool] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = bool(v.strip().strip('"').strip("'"))
    return out


def _read_dotenv_values(path: Path) -> dict[str, str]:
    """Internal helper for outbound provider health checks only; never printed."""
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def check_git_clean() -> dict[str, Any]:
    _, sha, _ = _run(["git", "rev-parse", "HEAD"])
    _, branch, _ = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    _, porcelain, _ = _run(["git", "status", "--porcelain"])
    dirty = [line for line in porcelain.splitlines() if line.strip()]
    status = "PASS" if not dirty else "FAIL"
    reason = (
        f"Clean working tree on {branch} at {sha}"
        if not dirty
        else f"Working tree is dirty on {branch} at {sha} ({len(dirty)} uncommitted/untracked entries: {', '.join(dirty[:8])})"
    )
    return {
        "check": "git_checkout",
        "status": status,
        "git_sha": sha,
        "branch": branch,
        "dirty_count": len(dirty),
        "dirty_entries": dirty,
        "reason": reason,
    }


def check_containers() -> dict[str, Any]:
    rc, out, err = _run(["docker", "compose", "ps", "--format", "json"])
    if rc != 0:
        return {
            "check": "containers_healthy",
            "status": "FAIL",
            "reason": f"docker compose ps failed: {err}",
            "services": {},
        }

    def _parse_ps(raw_text: str) -> dict[str, dict]:
        parsed: dict[str, dict] = {}
        for line in raw_text.splitlines():
            line = line.strip()
            if not line:
                continue
            obj = json.loads(line)
            svc = obj.get("Service") or obj.get("Name")
            parsed[svc] = obj
        return parsed

    svcs = _parse_ps(out)
    missing_or_down = [s for s in EXPECTED_SERVICES if s not in svcs or svcs[s].get("State") != "running"]
    started_via_compose = False
    if missing_or_down:
        _run(["docker", "compose", "up", "-d"], timeout=120)
        started_via_compose = True
        _, out, _ = _run(["docker", "compose", "ps", "--format", "json"])
        svcs = _parse_ps(out)

    service_checks: dict[str, Any] = {}
    all_ok = True

    with httpx.Client(trust_env=False, timeout=5.0) as local_client:
        http_targets = {
            "backend": "http://localhost:8000/health",
            "meeting-bot": "http://localhost:3000/health",
            "meeting-bot-2": "http://localhost:3001/health",
            "frontend": "http://localhost:5173/",
        }
        for svc in EXPECTED_SERVICES:
            info = svcs.get(svc) or {}
            running = info.get("State") == "running"
            entry: dict[str, Any] = {
                "running": running,
                "state": info.get("State", "missing"),
                "health_field": info.get("Health") or "none",
            }
            if svc in http_targets and running:
                try:
                    r = local_client.get(http_targets[svc])
                    entry["http_status"] = r.status_code
                    entry["healthy"] = 200 <= r.status_code < 400
                except Exception as exc:
                    entry["http_error"] = type(exc).__name__
                    entry["healthy"] = False
            elif svc == "redis" and running:
                rc_r, r_out, _ = _run(["docker", "compose", "exec", "-T", "redis", "redis-cli", "ping"])
                entry["ping"] = r_out
                entry["healthy"] = rc_r == 0 and r_out == "PONG"
            elif svc == "worker" and running:
                entry["healthy"] = True
                entry["note"] = "Container running (no Docker HEALTHCHECK configured on worker service)"
            else:
                entry["healthy"] = False

            if not entry["healthy"]:
                all_ok = False
            service_checks[svc] = entry

    return {
        "check": "containers_healthy",
        "status": "PASS" if all_ok else "FAIL",
        "started_via_compose": started_via_compose,
        "services": service_checks,
        "reason": (
            "All 6 compose services running and responsive (note: worker has no Docker HEALTHCHECK)"
            if all_ok
            else "One or more services failed health checks"
        ),
    }


def check_alembic() -> dict[str, Any]:
    rc_cur, cur_out, cur_err = _run(["docker", "compose", "exec", "-T", "backend", "alembic", "current"])
    rc_head, head_out, head_err = _run(["docker", "compose", "exec", "-T", "backend", "alembic", "heads"])
    if rc_cur != 0 or rc_head != 0:
        return {
            "check": "alembic_head",
            "status": "FAIL",
            "reason": f"Alembic command failed: {cur_err or head_err}",
        }
    cur_rev = cur_out.splitlines()[-1].strip() if cur_out else ""
    head_rev = head_out.splitlines()[-1].strip() if head_out else ""
    at_head = "(head)" in cur_rev or (cur_rev.split()[0] == head_rev.split()[0] if cur_rev and head_rev else False)
    return {
        "check": "alembic_head",
        "status": "PASS" if at_head else "FAIL",
        "current_revision": cur_rev,
        "head_revision": head_rev,
        "reason": f"Alembic current={cur_rev}, head={head_rev}",
    }


def check_plans_and_users() -> dict[str, Any]:
    plans_py = (BACKEND_DIR / "app" / "billing" / "plans.py").read_text(encoding="utf-8")
    catalogue_ids = re.findall(r'^(FREE|PRO|TEAM)\s*=\s*"([^"]+)"', plans_py, re.MULTILINE)
    catalogue_names = re.findall(r'name="([^"]+)"', plans_py)

    script = (
        "import json\n"
        "from sqlalchemy import text\n"
        "from app.db.database import engine\n"
        "with engine.connect() as c:\n"
        "    rows = c.execute(text('SELECT plan, COUNT(*) FROM users GROUP BY plan ORDER BY plan')).fetchall()\n"
        "print(json.dumps({str(k): int(v) for k, v in rows}))\n"
    )
    proc = subprocess.run(
        ["docker", "compose", "exec", "-T", "backend", "python", "-"],
        input=script,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != 0:
        return {
            "check": "test_users_by_plan",
            "status": "FAIL",
            "reason": f"Failed querying users table: {proc.stderr.strip()}",
        }
    user_counts = json.loads(proc.stdout.strip())

    # Check docs/README/benchmark plan for "Premium" vs "Team" mismatch
    mismatches: list[str] = []
    for doc_path in [ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md")), ROOT / "eval" / "MeetIQ_Benchmark_Plan.md"]:
        if not doc_path.exists():
            continue
        txt = doc_path.read_text(encoding="utf-8", errors="ignore")
        if re.search(r"\bpremium\b", txt, re.IGNORECASE):
            mismatches.append(str(doc_path.relative_to(ROOT)))

    code_plan_ids = [val for _, val in catalogue_ids]
    missing_plans = [p for p in code_plan_ids if user_counts.get(p, 0) == 0]
    ok = (not missing_plans) and ("premium" in code_plan_ids)
    reason_parts = [
        f"Code catalogue plans (backend/app/billing/plans.py): ids={code_plan_ids}, names={catalogue_names}.",
        f"DB users by plan: {user_counts}.",
    ]
    if missing_plans:
        reason_parts.append(f"Missing test users for code plans: {missing_plans}.")
    if mismatches:
        reason_parts.append(
            f"Naming mismatch: 'Premium' appears in {mismatches} whereas code defines 'team' ('Team'), not 'premium'."
        )
    return {
        "check": "test_users_by_plan",
        "status": "FAIL" if (missing_plans or mismatches) else "PASS",
        "code_plan_ids": code_plan_ids,
        "code_plan_names": catalogue_names,
        "db_user_counts": user_counts,
        "missing_code_plan_users": missing_plans,
        "doc_premium_mentions": mismatches,
        "reason": " ".join(reason_parts),
    }


def check_ai_providers() -> dict[str, Any]:
    masked = _read_dotenv_masked(BACKEND_DIR / ".env")
    values = _read_dotenv_values(BACKEND_DIR / ".env")

    def _rl_headers(headers: httpx.Headers) -> dict[str, str]:
        return {
            k: v
            for k, v in headers.items()
            if any(tok in k.lower() for tok in ("ratelimit", "rate-limit", "retry-after", "quota", "x-request"))
        }

    providers_spec = [
        (
            "gemini",
            "GEMINI_API_KEY",
            "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1",
            lambda key: {"x-goog-api-key": key},
        ),
        (
            "sarvam",
            "SARVAM_API_KEY",
            "https://api.sarvam.ai/v1/models",
            lambda key: {"api-subscription-key": key},
        ),
        (
            "jina",
            "JINA_API_KEY",
            "https://api.jina.ai/v1/models",
            lambda key: {"Authorization": f"Bearer {key}"},
        ),
        (
            "groq",
            "GROQ_API_KEY",
            "https://api.groq.com/openai/v1/models",
            lambda key: {"Authorization": f"Bearer {key}"},
        ),
    ]

    results: dict[str, Any] = {}
    all_ok = True
    any_missing = False

    with httpx.Client(timeout=15.0) as client:
        for name, env_key, url, header_fn in providers_spec:
            present = bool(masked.get(env_key))
            entry: dict[str, Any] = {
                "key_env_var": env_key,
                "key_status": "present" if present else "missing",
                "health_url": url,
            }
            if not present:
                any_missing = True
                all_ok = False
                entry["status"] = "BLOCKED"
                entry["reason"] = f"{env_key} is missing"
                results[name] = entry
                continue
            try:
                resp = client.get(url, headers=header_fn(values[env_key]))
                entry["http_status"] = resp.status_code
                entry["rate_limit_headers"] = _rl_headers(resp.headers)
                entry["status"] = "PASS" if 200 <= resp.status_code < 300 else "FAIL"
                if entry["status"] != "PASS":
                    all_ok = False
            except Exception as exc:
                entry["status"] = "FAIL"
                entry["error"] = f"{type(exc).__name__}: {exc}"
                all_ok = False
            results[name] = entry

    overall = "PASS" if all_ok else ("BLOCKED" if any_missing else "FAIL")
    return {
        "check": "ai_providers",
        "status": overall,
        "providers": results,
        "reason": "All 4 provider keys present and cheap GET /models health checks returned HTTP 200"
        if all_ok
        else "One or more AI provider keys missing or health checks failed",
    }


def check_time_sync() -> dict[str, Any]:
    if platform.system() == "Windows":
        rc_q, out_q, err_q = _run(["w32tm", "/query", "/status"])
        q_text = out_q or err_q
        service_running = rc_q == 0
        sync_source: Optional[str] = None
        if service_running:
            for line in q_text.splitlines():
                if line.lower().startswith("source:"):
                    sync_source = line.split(":", 1)[1].strip() or None
                    break

        rc_s, out_s, err_s = _run(
            ["w32tm", "/stripchart", "/computer:time.windows.com", "/samples:5", "/dataonly"],
            timeout=20,
        )
        samples = [float(m) for m in re.findall(r"([+-]\d+\.\d+)s", out_s)] if rc_s == 0 else []
        mean_offset = round(sum(samples) / len(samples), 6) if samples else None
        max_abs = round(max(abs(x) for x in samples), 6) if samples else None
        offset_ok = bool(samples) and max_abs is not None and max_abs < 1.0
        passed = service_running and offset_ok

        if not service_running:
            reason = (
                f"w32time service not running ({q_text}); measured offset vs time.windows.com={mean_offset}s "
                f"(max_abs={max_abs}s). Run in Administrator PowerShell: "
                "sc.exe config w32time start= auto; net start w32time; w32tm /resync"
            )
            status = "BLOCKED"
        elif not offset_ok:
            reason = f"w32time running (source={sync_source}) but clock offset {max_abs}s >= 1.0s threshold"
            status = "FAIL"
        else:
            reason = f"w32time running (source={sync_source}); offset={mean_offset}s (max_abs={max_abs}s < 1.0s)"
            status = "PASS"

        return {
            "check": "time_sync",
            "status": status,
            "service_running": service_running,
            "sync_source": sync_source,
            "offset_seconds": mean_offset,
            "max_abs_offset_seconds": max_abs,
            "output": q_text,
            "stripchart_output": out_s or err_s,
            "reason": reason,
        }
    rc, out, err = _run(["timedatectl", "status"])
    combined = out or err
    return {
        "check": "time_sync",
        "status": "PASS" if rc == 0 else "FAIL",
        "output": combined,
        "reason": combined,
    }


def check_tools() -> dict[str, Any]:
    tools: dict[str, Any] = {}

    def _py_module_installed(python_exe: str, mod: str) -> bool:
        rc, _, _ = _run([python_exe, "-c", f"import {mod}"])
        return rc == 0

    py_venv = str(VENV_PY) if VENV_PY.exists() else sys.executable
    py_eval = str(EVAL_VENV_PY) if EVAL_VENV_PY.exists() else py_venv

    pytest_cov_ok = _py_module_installed(py_venv, "pytest_cov")
    tools["pytest-cov"] = {
        "status": "PASS" if pytest_cov_ok else "FAIL",
        "location": py_venv if pytest_cov_ok else None,
        "install_cmd": None if pytest_cov_ok else f"{py_venv} -m pip install pytest-cov",
    }

    k6_path = shutil.which("k6") or (r"C:\Program Files\k6\k6.exe" if Path(r"C:\Program Files\k6\k6.exe").exists() else None)
    locust_ok = bool(shutil.which("locust")) or _py_module_installed(py_venv, "locust")
    tools["k6_or_locust"] = {
        "status": "PASS" if (k6_path or locust_ok) else "FAIL",
        "k6_path": k6_path,
        "locust_installed": locust_ok,
        "install_cmd": None if (k6_path or locust_ok) else "winget install k6 --source winget  (or: backend\\venv\\Scripts\\python.exe -m pip install locust)",
    }

    jiwer_ok = _py_module_installed(py_eval, "jiwer") or _py_module_installed(py_venv, "jiwer") or _py_module_installed(sys.executable, "jiwer")
    tools["jiwer"] = {
        "status": "PASS" if jiwer_ok else "FAIL",
        "location": py_eval if _py_module_installed(py_eval, "jiwer") else None,
        "install_cmd": None if jiwer_ok else f"{py_eval} -m pip install jiwer",
    }

    for cli_name, install_hint in [
        ("ffmpeg", "winget install Gyan.FFmpeg"),
        ("ffprobe", "winget install Gyan.FFmpeg"),
        ("psql", "winget install PostgreSQL.PostgreSQL.18"),
    ]:
        found = shutil.which(cli_name)
        tools[cli_name] = {
            "status": "PASS" if found else "FAIL",
            "path": found,
            "install_cmd": None if found else install_hint,
        }

    pip_audit_ok = bool(shutil.which("pip-audit")) or _py_module_installed(py_venv, "pip_audit")
    tools["pip-audit"] = {
        "status": "PASS" if pip_audit_ok else "FAIL",
        "install_cmd": None if pip_audit_ok else f"{py_venv} -m pip install pip-audit",
    }

    wg_gitleaks = list((Path.home() / "AppData/Local/Microsoft/WinGet/Packages").glob("Gitleaks.Gitleaks*/gitleaks.exe"))
    gitleaks_path = shutil.which("gitleaks") or (str(wg_gitleaks[0]) if wg_gitleaks else None)
    trufflehog_path = shutil.which("trufflehog")
    tools["gitleaks_or_trufflehog"] = {
        "status": "PASS" if (gitleaks_path or trufflehog_path) else "FAIL",
        "gitleaks_path": gitleaks_path,
        "trufflehog_path": trufflehog_path,
        "install_cmd": None if (gitleaks_path or trufflehog_path) else "winget install Gitleaks.Gitleaks  (or: winget install trufflesecurity.trufflehog)",
    }

    # Check pg_stat_statements in Postgres via backend container
    pgss_script = (
        "import json\n"
        "from sqlalchemy import text\n"
        "from app.db.database import engine\n"
        "with engine.connect() as c:\n"
        "    ext = c.execute(text(\"SELECT extversion FROM pg_extension WHERE extname='pg_stat_statements'\")).scalar()\n"
        "    ok = False\n"
        "    if ext:\n"
        "        c.execute(text('SELECT count(*) FROM pg_stat_statements')).scalar()\n"
        "        ok = True\n"
        "print(json.dumps({'version': ext, 'queryable': ok}))\n"
    )
    proc = subprocess.run(
        ["docker", "compose", "exec", "-T", "backend", "python", "-"],
        input=pgss_script,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    if proc.returncode == 0:
        pgss = json.loads(proc.stdout.strip())
        tools["pg_stat_statements"] = {
            "status": "PASS" if pgss.get("queryable") else "FAIL",
            "version": pgss.get("version"),
            "install_cmd": None if pgss.get("queryable") else "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;",
        }
    else:
        tools["pg_stat_statements"] = {
            "status": "FAIL",
            "error": proc.stderr.strip(),
            "install_cmd": "CREATE EXTENSION IF NOT EXISTS pg_stat_statements;",
        }

    missing = [k for k, v in tools.items() if v["status"] != "PASS"]
    return {
        "check": "tools",
        "status": "PASS" if not missing else "FAIL",
        "tools": tools,
        "missing": missing,
        "reason": "All required tools installed" if not missing else f"Missing tools: {', '.join(missing)}",
    }


def check_load_generator_locality() -> dict[str, Any]:
    base_url = os.environ.get("EVAL_BASE_URL", "http://localhost:8000")
    return {
        "check": "load_generator_locality",
        "status": "FAIL",
        "target_url": base_url,
        "same_host": True,
        "reason": (
            "Load generator runs on the same Windows host as the Docker Compose system under test "
            "(localhost:8000). Shared CPU/RAM and Docker Desktop port-proxy loopback make load-test "
            "latencies less reliable and non-representative of remote network conditions."
        ),
    }


def run_preflight() -> dict[str, Any]:
    checks = [
        check_git_clean(),
        check_containers(),
        check_alembic(),
        check_plans_and_users(),
        check_ai_providers(),
        check_time_sync(),
        check_tools(),
        check_load_generator_locality(),
    ]
    return {
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
    }


def format_text(report: dict[str, Any]) -> str:
    lines = [f"MeetIQ Phase 0 Pre-flight ({report['timestamp_utc']})", "=" * 72]
    for item in report["checks"]:
        lines.append(f"[{item['status']}] {item['check']}: {item['reason']}")
        if item["check"] == "ai_providers":
            for pname, pinfo in item["providers"].items():
                lines.append(
                    f"  - {pname}: key={pinfo['key_status']}, status={pinfo['status']}, "
                    f"http={pinfo.get('http_status', 'N/A')}, headers={pinfo.get('rate_limit_headers', {})}"
                )
        if item["check"] == "tools":
            for tname, tinfo in item["tools"].items():
                extra = f" | install: {tinfo['install_cmd']}" if tinfo.get("install_cmd") else ""
                lines.append(f"  - {tname}: {tinfo['status']}{extra}")
    return "\n".join(lines) + "\n"


def main() -> int:
    cur_np = os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or ""
    parts = [p.strip() for p in cur_np.split(",") if p.strip()]
    for item in ("127.0.0.1", "localhost", "::1"):
        if item not in parts:
            parts.append(item)
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = ",".join(parts)
    parser = argparse.ArgumentParser(description="Run MeetIQ Phase 0 pre-flight checks.")
    parser.add_argument("--out-dir", help="Directory to write preflight.json and preflight.txt")
    args = parser.parse_args()

    report = run_preflight()
    rendered = format_text(report)
    print(rendered)

    if args.out_dir:
        out_dir = Path(args.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "preflight.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        (out_dir / "preflight.txt").write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
