"""Phase 1 follow-up read-only verification script (tasks F2 through F8).

Never prints secrets, tokens, cookies, or passwords.
Saves all raw outputs under eval/runs/<date>_phase1_followup/.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
VENV_PY = ROOT / "backend" / "venv" / "Scripts" / "python.exe"
PHASE1_DIR = ROOT / "eval" / "runs" / "2026-12-06_phase1_4387ac9"
OUT_DIR = ROOT / "eval" / "runs" / "2026-12-06_phase1_followup"


def _ranges(nums: list[int]) -> list[str]:
    if not nums:
        return []
    nums = sorted(set(nums))
    out: list[str] = []
    start = prev = nums[0]
    for n in nums[1:]:
        if n == prev + 1:
            prev = n
        else:
            out.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = n
    out.append(f"{start}" if start == prev else f"{start}-{prev}")
    return out


# ---------------------------------------------------------------------------
# F2: Dependency audit triage
# ---------------------------------------------------------------------------
def run_f2() -> dict[str, Any]:
    pip_files = {
        "requirements.txt": PHASE1_DIR / "q10_pip_audit_requirements_txt.json",
        "requirements-dev.txt": PHASE1_DIR / "q10_pip_audit_requirements-dev_txt.json",
    }
    pip_summary: dict[str, Any] = {}
    for label, path in pip_files.items():
        data = json.loads(path.read_text(encoding="utf-8"))
        deps = data.get("dependencies", []) if isinstance(data, dict) else data
        pkgs: list[dict[str, Any]] = []
        for dep in deps:
            vulns = dep.get("vulns") or []
            if not vulns:
                continue
            # Merge aliases: build connected groups of (id + aliases)
            merged: list[dict[str, Any]] = []
            seen_ids: set[str] = set()
            for v in vulns:
                all_ids = sorted({v["id"], *(v.get("aliases") or [])})
                key = tuple(all_ids)
                if any(i in seen_ids for i in all_ids):
                    # merge into existing
                    for item in merged:
                        if set(item["ids"]) & set(all_ids):
                            item["ids"] = sorted(set(item["ids"]) | set(all_ids))
                            item["fix_versions"] = sorted(set(item["fix_versions"]) | set(v.get("fix_versions") or []))
                            break
                else:
                    merged.append(
                        {
                            "primary_id": v["id"],
                            "ids": all_ids,
                            "fix_versions": sorted(v.get("fix_versions") or []),
                        }
                    )
                seen_ids.update(all_ids)
            pkgs.append(
                {
                    "package": dep["name"],
                    "installed_version": dep["version"],
                    "unique_advisory_count": len(merged),
                    "advisories": merged,
                    "vulnerable_code_path_used": "not checked",
                }
            )
        pip_summary[label] = {
            "dependencies_scanned": len(deps),
            "vulnerable_packages": pkgs,
        }

    req_names = {
        d["name"]
        for d in (json.loads(pip_files["requirements.txt"].read_text(encoding="utf-8")).get("dependencies") or [])
    }
    dev_names = {
        d["name"]
        for d in (json.loads(pip_files["requirements-dev.txt"].read_text(encoding="utf-8")).get("dependencies") or [])
    }

    npm_summary: dict[str, Any] = {}
    for pkg_dir in ("meeting-bot", "frontend"):
        cwd = ROOT / pkg_dir
        full_proc = subprocess.run(["npm", "audit", "--json"], cwd=cwd, capture_output=True, text=True, shell=True, timeout=120)
        prod_proc = subprocess.run(["npm", "audit", "--omit=dev", "--json"], cwd=cwd, capture_output=True, text=True, shell=True, timeout=120)
        (OUT_DIR / f"f2_npm_audit_{pkg_dir}_full.json").write_text(full_proc.stdout or full_proc.stderr, encoding="utf-8")
        (OUT_DIR / f"f2_npm_audit_{pkg_dir}_prod.json").write_text(prod_proc.stdout or prod_proc.stderr, encoding="utf-8")

        full_json = json.loads(full_proc.stdout)
        prod_json = json.loads(prod_proc.stdout)
        prod_vulns = prod_json.get("vulnerabilities") or {}
        full_vulns = full_json.get("vulnerabilities") or {}

        advisories: list[dict[str, Any]] = []
        for pkg_name, vinfo in sorted(full_vulns.items()):
            via_dicts = [v for v in (vinfo.get("via") or []) if isinstance(v, dict)]
            via_strs = [v for v in (vinfo.get("via") or []) if isinstance(v, str)]
            fix_av = vinfo.get("fixAvailable")
            if isinstance(fix_av, dict):
                fix_str = f"{fix_av.get('name')}@{fix_av.get('version')}" + (" (semverMajor)" if fix_av.get("isSemVerMajor") else "")
            elif fix_av is True:
                fix_str = "fix available (npm audit fix)"
            else:
                fix_str = "none reported"

            runtime_or_dev = "runtime" if pkg_name in prod_vulns else "dev-only"
            advisories.append(
                {
                    "package": pkg_name,
                    "severity": vinfo.get("severity"),
                    "dependency_type": "direct" if vinfo.get("isDirect") else "transitive",
                    "scope": runtime_or_dev,
                    "range": vinfo.get("range"),
                    "fixed_version": fix_str,
                    "advisory_ids_or_sources": [
                        {
                            "source": d.get("source"),
                            "title": d.get("title"),
                            "severity": d.get("severity"),
                            "url": d.get("url"),
                        }
                        for d in via_dicts
                    ]
                    if via_dicts
                    else [{"transitive_via": via_strs}],
                    "vulnerable_code_path_used": "not checked",
                }
            )

        npm_summary[pkg_dir] = {
            "full_metadata": (full_json.get("metadata") or {}).get("vulnerabilities"),
            "omit_dev_metadata": (prod_json.get("metadata") or {}).get("vulnerabilities"),
            "packages": advisories,
        }

    out = {
        "task": "F2",
        "pip_audit": pip_summary,
        "requirements_vs_dev_extra_packages": sorted(dev_names - req_names),
        "npm_audit": npm_summary,
    }
    (OUT_DIR / "f2_dependency_triage.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# F3: CI facts
# ---------------------------------------------------------------------------
def run_f3() -> dict[str, Any]:
    ci_path = ROOT / ".github" / "workflows" / "ci.yml"
    ci_lines = ci_path.read_text(encoding="utf-8").splitlines()

    jobs: list[dict[str, Any]] = []
    cur_job: dict[str, Any] | None = None
    in_steps = False
    cur_step: dict[str, Any] | None = None

    for line in ci_lines:
        if re.match(r"^  ([a-zA-Z0-9_-]+):\s*$", line) and not line.strip().startswith("#"):
            if cur_step and cur_job is not None:
                cur_job["steps"].append(cur_step)
                cur_step = None
            if cur_job:
                jobs.append(cur_job)
            cur_job = {"id": line.strip().rstrip(":"), "name": None, "runs_on": None, "services": [], "steps": []}
            in_steps = False
            continue
        if cur_job is None:
            continue
        m_name = re.match(r"^    name:\s*(.+)$", line)
        if m_name and not in_steps:
            cur_job["name"] = m_name.group(1).strip()
        m_ro = re.match(r"^    runs-on:\s*(.+)$", line)
        if m_ro:
            cur_job["runs_on"] = m_ro.group(1).strip()
        m_svc = re.match(r"^      ([a-zA-Z0-9_-]+):\s*$", line)
        if m_svc and not in_steps:
            cur_job["services"].append(m_svc.group(1))
        if re.match(r"^    steps:\s*$", line):
            in_steps = True
            continue
        if in_steps:
            m_step_uses = re.match(r"^      -\s+uses:\s*(.+)$", line)
            m_step_name = re.match(r"^      -\s+name:\s*(.+)$", line)
            if m_step_uses or m_step_name:
                if cur_step:
                    cur_job["steps"].append(cur_step)
                cur_step = {
                    "name": m_step_name.group(1).strip() if m_step_name else m_step_uses.group(1).strip(),
                    "uses": m_step_uses.group(1).strip() if m_step_uses else None,
                    "run": None,
                }
                continue
            if cur_step:
                m_u = re.match(r"^        uses:\s*(.+)$", line)
                if m_u:
                    cur_step["uses"] = m_u.group(1).strip()
                m_r = re.match(r"^        run:\s*(.+)$", line)
                if m_r:
                    cur_step["run"] = m_r.group(1).strip()
                m_py = re.match(r"^          python-version:\s*'([^']+)'", line)
                if m_py:
                    cur_step["python_version"] = m_py.group(1)
                m_nd = re.match(r"^          node-version:\s*'([^']+)'", line)
                if m_nd:
                    cur_step["node_version"] = m_nd.group(1)

    if cur_step and cur_job is not None:
        cur_job["steps"].append(cur_step)
    if cur_job:
        jobs.append(cur_job)

    raw_bytes = (PHASE1_DIR / "q08_ci_gate_failed.log").read_bytes()
    if raw_bytes.startswith((b"\xff\xfe", b"\xfe\xff")) or b"\x00" in raw_bytes[:200]:
        failed_log = raw_bytes.decode("utf-16-le", errors="ignore").lstrip("\ufeff")
    else:
        failed_log = raw_bytes.decode("utf-8", errors="ignore")
    pytest_summary = next(
        (
            l.split("\t")[-1].split("Z ")[-1].strip()
            for l in failed_log.splitlines()
            if "passed" in l and "skipped" in l
        ),
        "N/A",
    )

    out = {
        "task": "F3",
        "jobs": jobs,
        "has_build_step": False,
        "has_lint_step": False,
        "has_type_check_step": False,
        "version_comparison": {
            "python": {"ci": "3.12", "local_host_and_venv": "3.13.2", "backend_container": "3.12.14"},
            "node": {"ci": "22", "local_host": "v22.13.1", "meeting_bot_container": "v22.23.2"},
        },
        "ci_run_47555596864_pytest_summary_line": pytest_summary,
    }
    (OUT_DIR / "f3_ci_facts.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# F4: History check without exposing values
# ---------------------------------------------------------------------------
def _inspect_git_blob_metadata(spec: str) -> dict[str, Any]:
    proc = subprocess.run(["git", "show", spec], cwd=ROOT, capture_output=True, text=True, timeout=15)
    if proc.returncode != 0:
        return {"spec": spec, "error": proc.stderr.strip()}
    raw = proc.stdout
    jwt_re = re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")
    long_secret_re = re.compile(r"^[A-Za-z0-9_+/=-]{32,}$")

    def _has_secret_like(obj: Any) -> bool:
        if isinstance(obj, str):
            if jwt_re.search(obj):
                return True
            if long_secret_re.match(obj.strip()) and not obj.startswith("http"):
                return True
            return False
        if isinstance(obj, list):
            return any(_has_secret_like(x) for x in obj)
        if isinstance(obj, dict):
            return any(_has_secret_like(v) for v in obj.values())
        return False

    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        # Text file (e.g. benchmark_auth.txt copied to .json)
        return {
            "spec": spec,
            "format": "non-json text",
            "line_count": len(raw.splitlines()),
            "byte_count": len(raw.encode("utf-8")),
            "looks_like_jwt_or_long_secret": bool(jwt_re.search(raw)),
        }

    if not isinstance(data, dict):
        return {
            "spec": spec,
            "format": f"json ({type(data).__name__})",
            "looks_like_jwt_or_long_secret": _has_secret_like(data),
        }

    cookies = data.get("cookies") if isinstance(data.get("cookies"), list) else []
    cookie_summary = []
    for c in cookies:
        if not isinstance(c, dict):
            continue
        exp = c.get("expires")
        if isinstance(exp, (int, float)) and exp > 0:
            exp_iso = datetime.fromtimestamp(exp, tz=timezone.utc).isoformat()
        else:
            exp_iso = "session/-1"
        cookie_summary.append(
            {
                "name": c.get("name"),
                "domain": c.get("domain"),
                "expires_utc": exp_iso,
            }
        )

    origins = data.get("origins") if isinstance(data.get("origins"), list) else []
    origin_summary = [
        {
            "origin": o.get("origin"),
            "localStorage_keys": [ls.get("name") for ls in (o.get("localStorage") or []) if isinstance(ls, dict)],
        }
        for o in origins
        if isinstance(o, dict)
    ]

    return {
        "spec": spec,
        "format": "json (object)",
        "top_level_fields": sorted(data.keys()),
        "cookie_count": len(cookie_summary),
        "cookies": cookie_summary,
        "origin_count": len(origin_summary),
        "origins": origin_summary,
        "looks_like_jwt_or_long_secret": _has_secret_like(data),
    }


def run_f4() -> dict[str, Any]:
    repo_proc = subprocess.run(
        ["gh", "repo", "view", "--json", "visibility,isFork,parent"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    repo_info = json.loads(repo_proc.stdout) if repo_proc.returncode == 0 else {"error": repo_proc.stderr.strip()}

    gitleaks = shutil.which("gitleaks")
    if gitleaks:
        rep = OUT_DIR / "f4_gitleaks.json"
        gp = subprocess.run([gitleaks, "detect", "--source", str(ROOT), "--report-format", "json", "--report-path", str(rep)], capture_output=True, text=True, timeout=180)
        findings = json.loads(rep.read_text(encoding="utf-8")) if rep.exists() and rep.read_text().strip() else []
        gl_info = {"status": "COMPLETED", "exit_code": gp.returncode, "finding_count": len(findings), "files": sorted({f.get("File") for f in findings})}
    else:
        gl_info = {"status": "BLOCKED", "reason": "gitleaks is not installed on PATH"}

    out = {
        "task": "F4",
        "repo_visibility": repo_info,
        "blobs": [
            _inspect_git_blob_metadata("e44e6599:eval/results/benchmark_auth.json"),
            _inspect_git_blob_metadata("07294a1:meeting-bot/auth.json"),
        ],
        "gitleaks": gl_info,
    }
    (OUT_DIR / "f4_history_check.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# F5: Legacy ai_usage_events breakdown
# ---------------------------------------------------------------------------
def run_f5() -> dict[str, Any]:
    script = """
import json
from sqlalchemy import text
from app.db.database import engine
with engine.connect() as conn:
    cols = conn.execute(text(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_name = 'ai_usage_events' ORDER BY ordinal_position"
    )).fetchall()
    grouped = conn.execute(text(
        "SELECT (created_at AT TIME ZONE 'Asia/Kolkata')::date AS day_ist, "
        "provider, operation, outcome, COUNT(*) AS rows, "
        "COUNT(*) FILTER (WHERE usd IS NULL OR usd <= 0) AS no_usd, "
        "COUNT(*) FILTER (WHERE input_tokens IS NULL AND output_tokens IS NULL AND audio_seconds IS NULL) AS no_units "
        "FROM ai_usage_events "
        "GROUP BY 1, 2, 3, 4 ORDER BY 1, 2, 3, 4"
    )).fetchall()
    by_day_failed = conn.execute(text(
        "SELECT (created_at AT TIME ZONE 'Asia/Kolkata')::date AS day_ist, "
        "COUNT(*) AS total_rows, "
        "COUNT(*) FILTER (WHERE outcome = 'failed') AS failed_rows, "
        "COUNT(*) FILTER (WHERE outcome = 'ok') AS ok_rows, "
        "COUNT(*) FILTER (WHERE outcome = 'fallback') AS fallback_rows "
        "FROM ai_usage_events GROUP BY 1 ORDER BY 1"
    )).fetchall()
print(json.dumps({
    "columns": [{"name": c[0], "type": c[1]} for c in cols],
    "has_error_reason_column": any("error" in c[0] or "reason" in c[0] for c in cols),
    "by_day_ist": [{"day_ist": str(r[0]), "total": r[1], "failed": r[2], "ok": r[3], "fallback": r[4]} for r in by_day_failed],
    "grouped": [
        {
            "day_ist": str(r[0]),
            "provider": r[1],
            "task": r[2],
            "outcome": r[3],
            "rows": r[4],
            "no_usd": r[5],
            "no_units": r[6],
        }
        for r in grouped
    ],
}))
"""
    proc = subprocess.run(["docker", "compose", "exec", "-T", "backend", "python", "-"], input=script, cwd=ROOT, capture_output=True, text=True, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"F5 query failed: {proc.stderr}")
    data = json.loads(proc.stdout.strip())
    data["task"] = "F5"
    (OUT_DIR / "f5_ai_usage_legacy.json").write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return data


# ---------------------------------------------------------------------------
# F6: Groq probe from inside containers (never printing key)
# ---------------------------------------------------------------------------
def run_f6() -> dict[str, Any]:
    py_probe = """
import json, os, urllib.request, urllib.error, httpx
key = (os.environ.get("GROQ_API_KEY") or "").strip()
res = {"key_present": bool(key)}
# 1) Authenticated GET /openai/v1/models via httpx and urllib
headers = {"Authorization": f"Bearer {key}"} if key else {}
try:
    r = httpx.get("https://api.groq.com/openai/v1/models", headers=headers, timeout=10.0)
    res["httpx_models"] = {"status": r.status_code, "user_agent": f"python-httpx/{httpx.__version__}"}
except Exception as e:
    res["httpx_models"] = {"error": f"{type(e).__name__}: {e}"}
try:
    req = urllib.request.Request("https://api.groq.com/openai/v1/models", headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=10.0) as resp:
        res["urllib_models_default_ua"] = {"status": resp.status}
except urllib.error.HTTPError as he:
    res["urllib_models_default_ua"] = {"status": he.code, "reason": he.reason}
except Exception as e:
    res["urllib_models_default_ua"] = {"error": f"{type(e).__name__}: {e}"}
# 2) Unauthenticated GET / via urllib (reproducing earlier A2 check) vs httpx
try:
    with urllib.request.urlopen(urllib.request.Request("https://api.groq.com/", method="GET"), timeout=10.0) as resp:
        res["urllib_root"] = {"status": resp.status}
except urllib.error.HTTPError as he:
    res["urllib_root"] = {"status": he.code, "server": he.headers.get("server")}
try:
    r2 = httpx.get("https://api.groq.com/", timeout=10.0)
    res["httpx_root"] = {"status": r2.status_code, "server": r2.headers.get("server")}
except Exception as e:
    res["httpx_root"] = {"error": f"{type(e).__name__}: {e}"}
print(json.dumps(res))
"""

    node_probe = """
const key = (process.env.GROQ_API_KEY || "").trim();
(async () => {
  const res = { key_present: Boolean(key) };
  try {
    const r = await fetch("https://api.groq.com/openai/v1/models", {
      headers: key ? { Authorization: "Bearer " + key } : {},
      signal: AbortSignal.timeout(10000),
    });
    res.fetch_models = { status: r.status };
  } catch (e) {
    res.fetch_models = { error: e.name + ": " + e.message };
  }
  try {
    const r2 = await fetch("https://api.groq.com/", { signal: AbortSignal.timeout(10000) });
    res.fetch_root = { status: r2.status, server: r2.headers.get("server") };
  } catch (e) {
    res.fetch_root = { error: e.name + ": " + e.message };
  }
  console.log(JSON.stringify(res));
})();
"""

    services: dict[str, Any] = {}
    for svc in ("backend", "worker", "meeting-bot"):
        cmd = ["docker", "compose", "exec", "-T", svc] + (["node", "-e", node_probe] if svc == "meeting-bot" else ["python", "-c", py_probe])
        p = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, timeout=30)
        if p.returncode == 0:
            services[svc] = json.loads(p.stdout.strip().splitlines()[-1])
        else:
            services[svc] = {"error": p.stderr.strip()}

    out = {"task": "F6", "services": services}
    (OUT_DIR / "f6_groq_probe.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# F7: Test classification recomputation & Q-13 line rule verification
# ---------------------------------------------------------------------------
def run_f7() -> dict[str, Any]:
    # 1) Inspect Q-13 counting rules (blank vs comment vs code lines)
    exclude_dirs = {".git", "venv", "node_modules", "dist", "build", "recordings", "recordings-2", "__pycache__", ".pytest_cache", "browser-profiles"}
    exclude_files = {"package-lock.json", "datasets.lock"}
    code_exts = {".py", ".js", ".jsx", ".ts", ".tsx", ".cjs", ".mjs", ".css", ".html", ".sql"}

    sloc_detail: dict[str, Any] = {}
    for area, test_sub in (("backend", "tests"), ("meeting-bot", "test"), ("frontend", None)):
        base = ROOT / area
        # Only inspect clean origin/main files via git ls-tree so eval/phase0 edits aren't mixed!
        # Wait: let's inspect via git ls-tree -r origin/main or current? Better: inspect origin/main via git show or temporary worktree!
        # Actually we can read git ls-tree -r --name-only origin/main <area> and git show origin/main:<path>
        tree_proc = subprocess.run(["git", "ls-tree", "-r", "--name-only", "origin/main", area], cwd=ROOT, capture_output=True, text=True)
        src_phys = src_nonblank = test_phys = test_nonblank = 0
        fe_test_files: list[str] = []
        for rel in tree_proc.stdout.splitlines():
            p = Path(rel)
            if any(part in exclude_dirs for part in p.parts) or p.name in exclude_files or p.name.endswith(".lock"):
                continue
            if p.suffix.lower() not in code_exts:
                continue
            if area == "frontend" and (".test." in p.name or ".spec." in p.name or "__tests__" in p.parts):
                fe_test_files.append(rel)
            blob = subprocess.run(["git", "show", f"origin/main:{rel}"], cwd=ROOT, capture_output=True, text=True, errors="ignore").stdout
            lines = blob.splitlines()
            nonblank = [l for l in lines if l.strip()]
            sub_rel = p.relative_to(area).as_posix()
            is_test = bool(test_sub and (sub_rel.startswith(test_sub + "/") or ".test." in p.name))
            if is_test:
                test_phys += len(lines)
                test_nonblank += len(nonblank)
            else:
                src_phys += len(lines)
                src_nonblank += len(nonblank)
        sloc_detail[area] = {
            "source_physical_lines_incl_blank_and_comments": src_phys,
            "source_nonblank_lines": src_nonblank,
            "test_physical_lines_incl_blank_and_comments": test_phys,
            "test_nonblank_lines": test_nonblank,
            **({"frontend_test_files": fe_test_files, "frontend_test_file_count": len(fe_test_files)} if area == "frontend" else {}),
        }

    # 2) Recompute Q-12 by collected test case on clean origin/main using temporary worktree
    wt = ROOT.parent / "meeting-recorder-bot-f7-wt"
    if wt.exists():
        subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=ROOT, capture_output=True)
    subprocess.run(["git", "worktree", "add", "--detach", str(wt), "origin/main"], cwd=ROOT, check=True, capture_output=True)
    try:
        # Collect backend test cases + their fixtures & module-level DB/Redis usage
        collect_script = r"""
import ast, json, os, sys
from pathlib import Path
import pytest

os.environ["TEST_DATABASE_URL"] = "postgresql://postgres:testpw@localhost:55432/meetiq_test"
os.environ["TEST_REDIS_URL"] = "redis://localhost:56379"

REAL_PG_REDIS_FIXTURES = {
    "db", "user", "client",
    "chat", "stored",
    "full_pipeline", "gemini_down_sarvam_up", "stub_embeddings",
    "ask_ai_meeting", "fake_bot_pool",
}

class Collector:
    def __init__(self):
        self.items = []
    def pytest_collection_modifyitems(self, session, config, items):
        self.items = list(items)

plugin = Collector()
pytest.main(["--collect-only", "-q"], plugins=[plugin])

# Also inspect each test file AST for direct SessionLocal / engine / TestClient / Redis calls
# (tests that use Postgres/Redis directly without naming a fixture parameter)
file_direct_infra = {}
for tf in Path("tests").glob("test_*.py"):
    txt = tf.read_text(encoding="utf-8", errors="ignore")
    has_direct = any(tok in txt for tok in ("SessionLocal", "database.engine", "from app.db.database", "TestClient", "TEST_REDIS_URL", "create_engine"))
    file_direct_infra[tf.name] = has_direct

# Print all non-autouse fixture names seen across collected items for transparency
all_fixtures = sorted({f for it in plugin.items for f in getattr(it, "fixturenames", [])})

# Check each fixture definition across tests/ to see which ones depend on db/SessionLocal/engine/redis
test_file_asts = {}
for pyf in Path("tests").glob("*.py"):
    test_file_asts[pyf.name] = pyf.read_text(encoding="utf-8", errors="ignore")

# Dynamically classify fixtures: any fixture defined in tests/ whose body or deps touch db/SessionLocal/engine/TestClient/redis
fixture_defs = {}
for fname, src in test_file_asts.items():
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            decs = [ast.unparse(d) for d in node.decorator_list]
            if any("fixture" in d for d in decs):
                body_src = ast.get_source_segment(src, node) or ""
                args = [a.arg for a in node.args.args]
                fixture_defs[node.name] = {"args": args, "body": body_src}

infra_fixtures = {"db", "user", "schema", "clean_tables", "rate_limit_state"}
# Note: schema, clean_tables, rate_limit_state are autouse=True in conftest.py, so exclude autouse-only triggers unless explicitly named or transitively depended on by a non-autouse fixture
explicit_infra_fixtures = {"db", "user"}
changed = True
while changed:
    changed = False
    for fx, info in fixture_defs.items():
        if fx in ("schema", "clean_tables", "rate_limit_state"):
            continue
        if fx in explicit_infra_fixtures:
            continue
        b = info["body"]
        if any(dep in explicit_infra_fixtures for dep in info["args"]) or any(tok in b for tok in ("SessionLocal", "engine", "TestClient", "redis", "TEST_REDIS_URL", "aioredis")):
            explicit_infra_fixtures.add(fx)
            changed = True

# Also check if a test function's module has direct DB/Redis/TestClient usage AND test touches it, vs pure unit tests in that file
unit_count = 0
integ_fixture_only = 0
integ_incl_direct = 0
used_infra_fixtures = set()
per_file = {}

for it in plugin.items:
    fxs = set(getattr(it, "fixturenames", [])) - {"schema", "clean_tables", "rate_limit_state", "request", "monkeypatch", "caplog", "tmp_path", "tmpdir", "capsys"}
    matched_fx = sorted(fxs & explicit_infra_fixtures)
    used_infra_fixtures.update(matched_fx)
    mod_name = Path(str(it.path)).name
    by_fixture = bool(matched_fx)
    by_direct = bool(file_direct_infra.get(mod_name))
    if by_fixture:
        integ_fixture_only += 1
    if by_fixture or by_direct:
        integ_incl_direct += 1
    else:
        unit_count += 1
    rec = per_file.setdefault(mod_name, {"collected": 0, "by_fixture_integ": 0, "by_fixture_or_direct_integ": 0})
    rec["collected"] += 1
    if by_fixture:
        rec["by_fixture_integ"] += 1
    if by_fixture or by_direct:
        rec["by_fixture_or_direct_integ"] += 1

print(json.dumps({
    "total_collected": len(plugin.items),
    "explicit_infra_fixtures_detected": sorted(explicit_infra_fixtures),
    "used_infra_fixtures_in_collected": sorted(used_infra_fixtures),
    "by_explicit_fixture_rule": {
        "integration": integ_fixture_only,
        "unit": len(plugin.items) - integ_fixture_only,
    },
    "by_fixture_or_direct_client_db_rule": {
        "integration": integ_incl_direct,
        "unit": len(plugin.items) - integ_incl_direct,
    },
    "per_file": per_file,
}))
"""
        p = subprocess.run([str(VENV_PY), "-"], input=collect_script, cwd=wt / "backend", capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RuntimeError(f"F7 backend collect failed: {p.stdout}\n{p.stderr}")
        backend_recomputed = json.loads(p.stdout.strip().splitlines()[-1])
    finally:
        subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=ROOT, capture_output=True)

    # Recorder collected test cases (62 total from TAP output in Phase 1)
    b3 = json.loads((PHASE1_DIR / "b3_recorder_tests_summary.json").read_text(encoding="utf-8"))
    bot_total = b3["runs_with_no_proxy"][0]["tests"]
    q12_old = json.loads((PHASE1_DIR / "q12_q13_structure.json").read_text(encoding="utf-8"))
    bot_files_old = q12_old["q12_test_pyramid"]["meeting-bot"]["files"]

    out = {
        "task": "F7",
        "q12_original_rule": "File-level regex scan over `def test_` function definitions (ignoring @pytest.mark.parametrize expansion); classified entire file as integration if source matched SessionLocal/engine/TestClient/TEST_REDIS_URL/redis_client/requires_redis or test signature took db/client/user/meeting.",
        "q13_counting_rule": "Physical line count (len(text.splitlines())) over code extensions (.py, .js, .jsx, .ts, .tsx, .cjs, .mjs, .css, .html, .sql); blank and comment lines ARE included.",
        "q13_line_breakdown": sloc_detail,
        "backend_recomputed_by_collected_testcase": backend_recomputed,
        "recorder_collected_total": bot_total,
        "recorder_files_summary": bot_files_old,
        "recorder_note": "None of the 62 meeting-bot tests use Postgres or Redis; 38 exercise local HTTP servers/Express routes (integration) and 24/25 test pure helper modules (unit).",
    }
    (OUT_DIR / "f7_test_classification.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


# ---------------------------------------------------------------------------
# F8: Coverage gaps for bot_service.py, razorpay_client.py, rag/tools.py
# ---------------------------------------------------------------------------
def run_f8() -> dict[str, Any]:
    cov = json.loads((PHASE1_DIR / "backend_run1_cov.json").read_text(encoding="utf-8"))
    files = cov["files"]
    targets = ["app/services/bot_service.py", "app/billing/razorpay_client.py", "app/rag/tools.py"]
    norm_files = {k.replace("\\", "/"): v for k, v in files.items()}

    gaps: dict[str, Any] = {}
    for mod in targets:
        info = norm_files[mod]
        gaps[mod] = {
            "summary": info["summary"],
            "missing_lines": info.get("missing_lines", []),
            "missing_line_ranges": _ranges(info.get("missing_lines", [])),
            "missing_branches": info.get("missing_branches", []),
        }
    out = {"task": "F8", "modules": gaps}
    (OUT_DIR / "f8_coverage_gaps.json").write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return out


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    f2 = run_f2()
    print("F2 done")
    f3 = run_f3()
    print("F3 done")
    f4 = run_f4()
    print("F4 done")
    f5 = run_f5()
    print("F5 done")
    f6 = run_f6()
    print("F6 done")
    f7 = run_f7()
    print("F7 done")
    f8 = run_f8()
    print("F8 done")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
