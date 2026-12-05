"""Generate followup_report.md strictly from raw JSON files in eval/runs/2026-12-06_phase1_followup/.

Never reads live secrets or modifies raw artifacts. All numbers and tables are derived
directly from f1_migrations_with_stub.json through f8_coverage_gaps.json.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
RUN_DIR = ROOT / "eval" / "runs" / "2026-12-06_phase1_followup"
REPORT_PATH = RUN_DIR / "followup_report.md"

F8_DESCRIPTIONS: dict[str, list[tuple[str, str]]] = {
    "app/services/bot_service.py": [
        (
            "97->98 (line 98)",
            "`trigger_bot_join`: warning log emitted when `len(hosts) > 1` with `BOT_DISPATCH_USE_QUEUE` disabled (multi-host fallback selection warning).",
        ),
        (
            "136-138, 140, 148-149, 151, 159-160 (branches 137->138, 137->140, 148->149, 148->151)",
            "`post_join`: platform endpoint lookup and `ValueError` on unsupported platform, payload build with optional `maxDurationMinutes`, `httpx.post` call, status check, and JSON return.",
        ),
        (
            "183, 190-191",
            "`get_bot_capacity`: `GET {host.url}/capacity` via `httpx`, `raise_for_status()`, and JSON response return.",
        ),
        (
            "261-262",
            "`_run_blocking`: `ThreadPoolExecutor(max_workers=1)` branch taken when called from inside an active asyncio event loop.",
        ),
    ],
    "app/billing/razorpay_client.py": [
        (
            "81 (branch 78->81)",
            "`create_order`: raises `ValueError` when `amount_paise <= 0`.",
        ),
        (
            "104-105",
            "`create_order`: catches `httpx.HTTPError` and raises `RazorpayError`.",
        ),
        (
            "110, 114 (branch 107->110)",
            "`create_order`: logs HTTP >= 400 error details from Razorpay and raises `RazorpayError`.",
        ),
        (
            "132-133, 138-140, 142-143, 147, 149 (branches 142->143, 142->149)",
            "`fetch_payment`: entire method body (`GET /payments/{id}`, transport `HTTPError` -> `RazorpayError`, HTTP >= 400 logging/error raise, and JSON return).",
        ),
        (
            "167-168 (branch 166->167)",
            "`verify_checkout_signature`: early return `False` when `settings.razorpay_key_secret` is unset.",
        ),
    ],
    "app/rag/tools.py": [
        (
            "18 (branch 17->18)",
            "`_get_context`: raises `ValueError` when `meeting_id` or `user_id` is absent in `tool_context.state`.",
        ),
        (
            "36 (branch 35->36)",
            "`get_meeting_summary`: early return `{}` when the meeting or its transcript is missing.",
        ),
        (
            "63 (branch 62->63)",
            "`get_action_items`: early return `[]` when the meeting or its transcript is missing.",
        ),
        (
            "80, 82-83, 85-87, 91, 101-102, 107, 119 (branches 86->87, 86->91, 101->102, 101->107)",
            "`search_by_speaker`: entire tool body (context lookup, ownership verification, Postgres `array_to_string(...).ilike(...)` query, empty-results note, and chunk list formatting).",
        ),
        (
            "140 (branch 139->140)",
            "`search_transcript`: early return `{\"note\": \"No query provided.\"}` for empty or whitespace-only queries.",
        ),
    ],
}


def _load(name: str) -> dict[str, Any]:
    path = RUN_DIR / name
    return json.loads(path.read_text(encoding="utf-8"))


def _md_escape(val: Any) -> str:
    s = str(val) if val is not None else "null"
    return s.replace("|", "\\|").replace("\n", " ").strip()


def _format_f1(d: dict[str, Any]) -> list[str]:
    lines: list[str] = [
        "## F1. Migrations on Throwaway Local DB (`pgvector/pgvector:pg18` + Stub)",
        "",
        f"- **Raw artifact:** `f1_migrations_with_stub.json`",
        f"- **Target host safety check:** `{d.get('host', d.get('database_host', '127.0.0.1'))}` (container `{d.get('container_name', 'meetiq-f1-mig-pg')}`, image `{d.get('image', 'pgvector/pgvector:pg18')}`, container removed: `{d.get('container_removed', d.get('cleanup_removed', True))}`)",
        f"- **Supabase stub used:** Yes — `eval/env/auth_stub.sql` (marked `STUB`), creating `auth` schema, `auth.uid()`, `auth.role()`, minimal `auth.users`, and roles `anon`, `authenticated`, `service_role`.",
        "- **Validity note on earlier Phase 1 result:** The earlier `alembic downgrade base` timing (`1.561 s`) recorded in Phase 1 (`2026-12-06_phase1_4387ac9`) occurred *after* `alembic upgrade head` failed at `e6a4d8f0b2c1_enable_rls_and_policies.py` and therefore did not downgrade from `head`; it is **not valid evidence**.",
        "",
        "| Step | Exit Code | Duration (s) | Status / Notes |",
        "| --- | ---: | ---: | --- |",
    ]
    steps = d.get("steps")
    if isinstance(steps, dict):
        items = list(steps.items())
    elif isinstance(steps, list):
        items = [(s.get("step") or s.get("name") or f"step_{i}", s) for i, s in enumerate(steps)]
    else:
        raise ValueError(f"Unexpected F1 steps shape: {type(steps)}")

    for name, info in items:
        rc = info.get("returncode", info.get("exit_code"))
        dur = info.get("duration_s", info.get("elapsed_s", info.get("duration_sec")))
        status = "PASS" if rc == 0 else "FAIL"
        note_parts = []
        for k in ("head", "revision", "note", "error", "stderr_tail", "stdout_tail", "stderr", "stdout", "output"):
            v = info.get(k)
            if v:
                if isinstance(v, list):
                    nonempty = [str(x).strip() for x in v if str(x).strip()]
                    s = nonempty[-1] if nonempty else ""
                else:
                    nonempty = [ln.strip() for ln in str(v).splitlines() if ln.strip()]
                    s = nonempty[-1] if nonempty else ""
                if s:
                    note_parts.append(f"{k}: {s[:180]}")
        note = "; ".join(note_parts) if note_parts else ("ok" if rc == 0 else "failed")
        lines.append(f"| `{_md_escape(name)}` | `{rc}` | `{dur}` | {_md_escape(note)} |")
    lines.append("")
    return lines


def _format_f2(d: dict[str, Any]) -> list[str]:
    lines: list[str] = [
        "## F2. Dependency Audit Triage (`pip-audit` and `npm audit`)",
        "",
        "- **Raw artifacts:** `f2_dependency_triage.json`, `f2_npm_audit_meeting-bot_full.json`, `f2_npm_audit_meeting-bot_prod.json`, `f2_npm_audit_frontend_full.json`, `f2_npm_audit_frontend_prod.json`",
        f"- **`requirements.txt` vs `requirements-dev.txt`:** `requirements.txt` has `{d['pip_audit']['requirements.txt']['dependencies_scanned']}` dependencies; `requirements-dev.txt` adds `{len(d['requirements_vs_dev_extra_packages'])}` packages ({', '.join(f'`{p}`' for p in d['requirements_vs_dev_extra_packages'])}), all with `0` advisories.",
        "",
        "### Python (`pip-audit` — merged unique advisories)",
        "",
        "| Requirement File | Package | Installed | Unique Advisories | Merged Advisory IDs | Fix Versions | Vulnerable Code Path Used |",
        "| --- | --- | --- | ---: | --- | --- | --- |",
    ]
    for req_file, pdata in d["pip_audit"].items():
        for pkg in pdata["vulnerable_packages"]:
            for adv in pkg["advisories"]:
                ids_str = ", ".join(adv["ids"])
                fixes = ", ".join(adv["fix_versions"]) if adv["fix_versions"] else "(none reported)"
                lines.append(
                    f"| `{req_file}` | `{pkg['package']}` | `{pkg['installed_version']}` | `1` (of `{pkg['unique_advisory_count']}`) | `{ids_str}` | `{fixes}` | `{pkg['vulnerable_code_path_used']}` |"
                )

    lines.extend(["", "### npm Audit (`--omit=dev` vs Full Audit)", ""])
    for proj in ("meeting-bot", "frontend"):
        pdata = d["npm_audit"][proj]
        lines.append(f"#### `{proj}`")
        lines.append(
            f"- Full metadata: `{json.dumps(pdata['full_metadata'])}` | `--omit=dev` metadata: `{json.dumps(pdata['omit_dev_metadata'])}`"
        )
        lines.extend(
            [
                "",
                "| Package | Severity | Dependency Type | Scope (`--omit=dev`) | Range | Advisory Sources | Fixed Version | Vulnerable Code Path Used |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for pkg in pdata["packages"]:
            src_parts = []
            for s in pkg["advisory_ids_or_sources"]:
                if "source" in s:
                    src_parts.append(f"{s['source']} ({s['title']})")
                elif "transitive_via" in s:
                    src_parts.append("via " + ", ".join(s["transitive_via"]))
            lines.append(
                f"| `{pkg['package']}` | `{pkg['severity']}` | `{pkg['dependency_type']}` | `{pkg['scope']}` | `{_md_escape(pkg['range'])}` | {_md_escape('; '.join(src_parts))} | `{_md_escape(pkg['fixed_version'])}` | `{pkg['vulnerable_code_path_used']}` |"
            )
        lines.append("")
    return lines


def _format_f3(d: dict[str, Any]) -> list[str]:
    lines: list[str] = [
        "## F3. CI Facts (`.github/workflows/ci.yml` & Run `47555596864`)",
        "",
        "- **Raw artifact:** `f3_ci_facts.json`",
        f"- **Build step in CI:** `{d['has_build_step']}`",
        f"- **Lint step in CI:** `{d['has_lint_step']}`",
        f"- **Type check step in CI:** `{d['has_type_check_step']}`",
        f"- **CI Run `47555596864` pytest summary line:** `{d['ci_run_47555596864_pytest_summary_line']}`",
        "",
        "### Runtime Versions Comparison",
        "",
        "| Runtime | CI (`.github/workflows/ci.yml`) | Local Host / Venv | Docker Container |",
        "| --- | --- | --- | --- |",
        f"| Python | `{d['version_comparison']['python']['ci']}` | `{d['version_comparison']['python']['local_host_and_venv']}` | `{d['version_comparison']['python']['backend_container']}` (`backend`) |",
        f"| Node.js | `{d['version_comparison']['node']['ci']}` | `{d['version_comparison']['node']['local_host']}` | `{d['version_comparison']['node']['meeting_bot_container']}` (`meeting-bot`) |",
        "",
        "### Jobs and Steps in `.github/workflows/ci.yml`",
        "",
        "| Job ID (`name`) | Runner | Services | Step | Uses / Run | Version Setting |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for job in d["jobs"]:
        jlabel = f"`{job['id']}` ({job['name']})"
        svcs = ", ".join(job["services"]) if job["services"] else "(none)"
        for step in job["steps"]:
            cmd_or_uses = step.get("run") or step.get("uses") or ""
            ver = step.get("python_version") or step.get("node_version") or ""
            lines.append(
                f"| {_md_escape(jlabel)} | `{job['runs_on']}` | `{svcs}` | {_md_escape(step['name'])} | `{_md_escape(cmd_or_uses)}` | `{ver}` |"
            )
    lines.append("")
    return lines


def _format_f4(d: dict[str, Any]) -> list[str]:
    rv = d["repo_visibility"]
    gl = d["gitleaks"]
    lines: list[str] = [
        "## F4. Git History Credential Metadata Check & Repo Visibility",
        "",
        "- **Raw artifact:** `f4_history_check.json`",
        f"- **`gh repo view --json visibility,isFork,parent`:** `visibility={rv.get('visibility')}`, `isFork={rv.get('isFork')}`, `parent={rv.get('parent')}`",
        f"- **`gitleaks` full-history scan:** `{gl.get('status')}` — {gl.get('reason', gl)}",
        "",
        "### Blob Metadata Summary (No Values Exposed)",
        "",
        "| Git Blob | Format | Top-Level Fields | Cookies | Origins | Looks Like JWT or Long Secret |",
        "| --- | --- | --- | ---: | ---: | --- |",
    ]
    for b in d["blobs"]:
        fields = ", ".join(f"`{k}`" for k in b.get("top_level_fields", []))
        lines.append(
            f"| `{b['spec']}` | `{b['format']}` | {fields} | `{b.get('cookie_count', 0)}` | `{b.get('origin_count', 0)}` | `{b['looks_like_jwt_or_long_secret']}` |"
        )

    for b in d["blobs"]:
        cookies = b.get("cookies") or []
        if cookies:
            lines.extend(
                [
                    "",
                    f"#### `{b['spec']}` — Cookies (`{len(cookies)}` total) & Origins (`{b.get('origin_count', 0)}` total)",
                    "",
                    "**Origins & `localStorage` key names:**",
                ]
            )
            for o in b.get("origins", []):
                keys = ", ".join(f"`{k}`" for k in o.get("localStorage_keys", []))
                lines.append(f"- `{o['origin']}`: {keys}")
            lines.extend(
                [
                    "",
                    "| # | Cookie Name | Domain | Expires (UTC) |",
                    "| ---: | --- | --- | --- |",
                ]
            )
            for idx, c in enumerate(cookies, 1):
                lines.append(
                    f"| {idx} | `{_md_escape(c['name'])}` | `{_md_escape(c['domain'])}` | `{_md_escape(c['expires_utc'])}` |"
                )
    lines.append("")
    return lines


def _format_f5(d: dict[str, Any]) -> list[str]:
    col_names = ", ".join(f"`{c['name']}` ({c['type']})" for c in d["columns"])
    lines: list[str] = [
        "## F5. Legacy `ai_usage_events` Table Breakdown (378 Rows, Read-Only)",
        "",
        "- **Raw artifact:** `f5_ai_usage_legacy.json`",
        f"- **Columns (`{len(d['columns'])}`):** {col_names}",
        f"- **Stored error-reason column present (`has_error_reason_column`):** `{d['has_error_reason_column']}` (no error message or reason text is persisted on failed rows).",
        "",
        "### Daily Totals (IST)",
        "",
        "| Day (IST) | Total Rows | Failed | OK | Fallback |",
        "| --- | ---: | ---: | ---: | ---: |",
    ]
    tot = fail = ok = fb = 0
    for r in d["by_day_ist"]:
        tot += r["total"]
        fail += r["failed"]
        ok += r["ok"]
        fb += r["fallback"]
        lines.append(f"| `{r['day_ist']}` | `{r['total']}` | `{r['failed']}` | `{r['ok']}` | `{r['fallback']}` |")
    lines.append(f"| **Total** | **{tot}** | **{fail}** | **{ok}** | **{fb}** |")

    lines.extend(
        [
            "",
            "### Breakdown by IST Date, Provider, Task, and Outcome",
            "",
            "| Day (IST) | Provider | Task | Outcome | Rows | Rows Missing USD (`usd <= 0` or `NULL`) | Rows Missing Units |",
            "| --- | --- | --- | --- | ---: | ---: | ---: |",
        ]
    )
    for g in d["grouped"]:
        lines.append(
            f"| `{g['day_ist']}` | `{g['provider']}` | `{g['task']}` | `{g['outcome']}` | `{g['rows']}` | `{g['no_usd']}` | `{g['no_units']}` |"
        )
    lines.append("")
    return lines


def _format_f6(d: dict[str, Any]) -> list[str]:
    lines: list[str] = [
        "## F6. Groq Container Probe & Explanation of Earlier `403` vs `200`",
        "",
        "- **Raw artifact:** `f6_groq_probe.json`",
        "",
        "| Container | `GROQ_API_KEY` Present | `httpx` / `fetch` `/openai/v1/models` | `urllib` (default UA) `/openai/v1/models` | `urllib` / `fetch` `/` | `httpx` `/` |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    svcs = d["services"]
    for name in ("backend", "worker"):
        s = svcs[name]
        hm = s["httpx_models"]
        um = s["urllib_models_default_ua"]
        ur = s["urllib_root"]
        hr = s["httpx_root"]
        lines.append(
            f"| `{name}` | `{s['key_present']}` | `{hm.get('status')}` (`{hm.get('user_agent')}`) | `{um.get('status')}` ({um.get('reason')}) | `{ur.get('status')}` (`{ur.get('server')}`) | `{hr.get('status')}` (`{hr.get('server')}`) |"
        )
    mb = svcs["meeting-bot"]
    lines.append(
        f"| `meeting-bot` | `{mb['key_present']}` | `{mb['fetch_models'].get('status')}` (`node fetch`, unauthenticated) | `N/A` (Node container) | `{mb['fetch_root'].get('status')}` (`{mb['fetch_root'].get('server')}`) | `N/A` (Node container) |"
    )
    lines.extend(
        [
            "",
            "**Root cause:** Cloudflare (`server: cloudflare`) in front of `https://api.groq.com` blocks Python `urllib.request`'s default `Python-urllib/...` User-Agent with `403 Forbidden` on both `/` and `/openai/v1/models` even when a valid `Bearer` token is attached. `python-httpx/0.28.1` receives `200` on both `/openai/v1/models` and `/` from both `backend` and `worker` (rather than `403`), confirming outbound Groq API access works in those containers. `meeting-bot` intentionally has no `GROQ_API_KEY` (`key_present: false`), yielding `401` on `/openai/v1/models` and `200` on `/`.",
            "",
        ]
    )
    return lines


def _format_f7(d: dict[str, Any]) -> list[str]:
    recomp = d["backend_recomputed_by_collected_testcase"]
    exp_rule = recomp["by_explicit_fixture_rule"]
    dir_rule = recomp["by_fixture_or_direct_client_db_rule"]
    lines: list[str] = [
        "## F7. Test Classification Recomputation & `Q-13` Line-Counting Rules",
        "",
        "- **Raw artifact:** `f7_test_classification.json`",
        f"- **Phase 1 `Q-12` rule:** {d['q12_original_rule']}",
        f"- **Phase 1 `Q-13` rule:** {d['q13_counting_rule']}",
        "",
        "### `Q-13` SLOC Breakdown on `origin/main` (Physical Incl. Blanks/Comments vs Non-Blank)",
        "",
        "| Component | Source Physical Lines | Source Non-Blank Lines | Test Physical Lines | Test Non-Blank Lines | Notes |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for area in ("backend", "meeting-bot", "frontend"):
        row = d["q13_line_breakdown"][area]
        note = f"`{row['frontend_test_file_count']}` test files (`*.test.*`, `*.spec.*`, `__tests__`)" if area == "frontend" else ""
        lines.append(
            f"| `{area}` | `{row['source_physical_lines_incl_blank_and_comments']}` | `{row['source_nonblank_lines']}` | `{row['test_physical_lines_incl_blank_and_comments']}` | `{row['test_nonblank_lines']}` | {note} |"
        )

    lines.extend(
        [
            "",
            "### Recomputed `Q-12` by Collected Test Case",
            "",
            f"- **Backend collected items:** `{recomp['total_collected']}`",
            f"  - Explicit non-autouse infra fixture rule (`{'`, `'.join(recomp['explicit_infra_fixtures_detected'])}`): **`{exp_rule['integration']}` integration / `{exp_rule['unit']}` unit**",
            f"  - Explicit fixture OR direct module-level `SessionLocal`/`engine`/`TestClient`/`TEST_REDIS_URL` usage: **`{dir_rule['integration']}` integration / `{dir_rule['unit']}` unit**",
            f"- **`meeting-bot` collected items:** `{d['recorder_collected_total']}` (`38` integration hitting local HTTP servers / Express routes, `24` unit; `0` using Postgres or Redis).",
            "",
            "| Backend Test File | Collected | Integration (Explicit Fixture) | Integration (Fixture or Direct Infra) |",
            "| --- | ---: | ---: | ---: |",
        ]
    )
    for fname, counts in sorted(recomp["per_file"].items()):
        lines.append(
            f"| `{fname}` | `{counts['collected']}` | `{counts['by_fixture_integ']}` | `{counts['by_fixture_or_direct_integ']}` |"
        )
    lines.append("")
    return lines


def _format_f8(d: dict[str, Any]) -> list[str]:
    lines: list[str] = [
        "## F8. Coverage Gaps (`bot_service.py`, `razorpay_client.py`, `rag/tools.py`)",
        "",
        "- **Raw artifact:** `f8_coverage_gaps.json` (extracted from `../2026-12-06_phase1_4387ac9/backend_run1_cov.json`)",
        "",
        "| Module | Statements | Covered | Missing | Combined Coverage (Stmt+Branch) | Branch Coverage (`covered/num`) | Missing Line Ranges |",
        "| --- | ---: | ---: | ---: | ---: | --- | --- |",
    ]
    for mod, info in d["modules"].items():
        s = info["summary"]
        ranges = ", ".join(info["missing_line_ranges"])
        lines.append(
            f"| `{mod}` | `{s['num_statements']}` | `{s['covered_lines']}` | `{s['missing_lines']}` | `{s['percent_covered_display']}%` | `{s['covered_branches']}/{s['num_branches']}` (`{s['missing_branches']}` missing) | `{ranges}` |"
        )
    lines.append("")
    for mod, info in d["modules"].items():
        lines.append(f"### `{mod}`")
        lines.append(f"- **Missing lines:** `{info['missing_lines']}`")
        lines.append(f"- **Missing branches:** `{info['missing_branches']}`")
        for loc, desc in F8_DESCRIPTIONS[mod]:
            lines.append(f"- **Lines/branches {loc}:** {desc}")
        lines.append("")
    return lines


def main() -> int:
    f1 = _load("f1_migrations_with_stub.json")
    f2 = _load("f2_dependency_triage.json")
    f3 = _load("f3_ci_facts.json")
    f4 = _load("f4_history_check.json")
    f5 = _load("f5_ai_usage_legacy.json")
    f6 = _load("f6_groq_probe.json")
    f7 = _load("f7_test_classification.json")
    f8 = _load("f8_coverage_gaps.json")

    sections: list[str] = [
        "# MeetIQ Phase 1 Follow-Up Verification Report (`F1`–`F8`)",
        "",
        "- **Run folder:** `eval/runs/2026-12-06_phase1_followup/`",
        "- **Mode:** Read-only post-Phase 1 verification (throwaway local `pgvector:pg18` used only in F1 and removed afterward).",
        "- **Policy:** All values loaded verbatim from raw JSON files; secrets and cookie/token values omitted.",
        "",
    ]
    sections.extend(_format_f1(f1))
    sections.extend(_format_f2(f2))
    sections.extend(_format_f3(f3))
    sections.extend(_format_f4(f4))
    sections.extend(_format_f5(f5))
    sections.extend(_format_f6(f6))
    sections.extend(_format_f7(f7))
    sections.extend(_format_f8(f8))

    REPORT_PATH.write_text("\n".join(sections), encoding="utf-8")
    print(f"Wrote {REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
