"""Generate phase1_report.md from Part A closeout and Part B Phase 1 raw artifacts."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _load(path: Path) -> Any:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def generate_report(closeout_dir: Path, phase1_dir: Path, meta: dict[str, Any]) -> str:
    env_close = _load(closeout_dir / "env.json") or {}
    env_p1 = _load(phase1_dir / "env.json") or {}
    c_proxy = _load(closeout_dir / "a2_container_proxy_check.json") or {}
    rtt_proxy = _load(closeout_dir / "0-01_network_rtt_proxy_summary.json") or {}
    rtt_direct = _load(closeout_dir / "0-01_network_rtt_direct_summary.json") or {}
    supa = _load(closeout_dir / "a3_supabase_safety.json") or {}
    t_sync = _load(closeout_dir / "a3_time_sync.json") or {}
    cost_sum = _load(closeout_dir / "a4_cost_summary.json") or {}

    b2 = _load(phase1_dir / "b2_backend_tests_summary.json") or {}
    b3 = _load(phase1_dir / "b3_recorder_tests_summary.json") or {}
    q08 = _load(phase1_dir / "q08_ci_gate_proof.json") or {}
    q09 = _load(phase1_dir / "q09_lint_typecheck.json") or {}
    q10 = _load(phase1_dir / "q10_dependency_audits.json") or {}
    b5_sec = _load(phase1_dir / "b5_secrets_scan.json") or {}
    q11 = _load(phase1_dir / "q11_migrations.json") or {}
    q12_q13 = _load(phase1_dir / "q12_q13_structure.json") or {}

    lines: list[str] = []
    lines.append("# MeetIQ Phase 0 Closeout & Phase 1 Report")
    lines.append("")
    lines.append(f"- **Phase 0 Closeout Directory:** `{closeout_dir.as_posix()}`")
    lines.append(f"- **Phase 1 Run Directory:** `{phase1_dir.as_posix()}`")
    lines.append(f"- **Date / Timezone:** {env_p1.get('timestamp_local', 'N/A')} ({env_p1.get('timezone', 'N/A')} {env_p1.get('utc_offset', '')})")
    lines.append("")

    # Branches / SHAs table (explicitly required)
    lines.append("## Branch & Commit Reference")
    lines.append("")
    lines.append("| Branch / Ref | Git SHA | Purpose |")
    lines.append("|---|---|---|")
    lines.append(f"| `origin/main` | `{meta['main_sha']}` | Clean Phase 1 system-under-test worktree (B1–B7) |")
    lines.append(f"| `eval/phase0` | `{meta['eval_phase0_sha']}` | Phase 0 instrumentation + harness commits (contains 3 extra DB pool tests) |")
    lines.append("")

    # 1. Environment
    os_info = env_p1.get("os") or {}
    cpu = env_p1.get("cpu") or {}
    ram = env_p1.get("ram") or {}
    runtimes = env_p1.get("runtimes") or {}
    docker_v = env_p1.get("docker_versions") or {}
    proxy = env_close.get("proxy") or env_p1.get("proxy") or {}

    lines.append("## 1. Environment")
    lines.append("")
    lines.append("| Property | Value |")
    lines.append("|---|---|")
    lines.append(f"| Named Environment | `{env_p1.get('environment_name', 'N/A')}` |")
    lines.append(f"| OS | {os_info.get('platform', 'N/A')} |")
    lines.append(f"| CPU | {cpu.get('model', 'N/A')} ({cpu.get('physical_cores', 'N/A')} physical / {cpu.get('logical_cores', 'N/A')} logical cores) |")
    lines.append(f"| RAM | {ram.get('total_gb', 'N/A')} GB |")
    lines.append(f"| Docker / Compose | {docker_v.get('docker', 'N/A')} / {docker_v.get('docker_compose', 'N/A')} |")
    lines.append(f"| Python (venv / container) | {runtimes.get('python_backend_venv', 'N/A')} / {runtimes.get('python_backend_container', 'N/A')} |")
    lines.append(f"| Node (host / container) | {runtimes.get('node_host', 'N/A')} / {runtimes.get('node_meeting_bot_container', 'N/A')} |")
    lines.append(f"| Shell Proxy Env (masked host only) | `HTTP_PROXY={proxy.get('HTTP_PROXY')}`, `HTTPS_PROXY={proxy.get('HTTPS_PROXY')}`, `ALL_PROXY={proxy.get('ALL_PROXY')}`, `NO_PROXY={proxy.get('NO_PROXY')}` |")
    lines.append("")

    # 2. Part A results
    lines.append("## 2. Part A: Phase 0 Closeout Results")
    lines.append("")
    lines.append("### A1. Git Hygiene")
    lines.append("")
    lines.append(f"- `.gitignore` updated to ignore only `eval/runs/`, `eval/.env.eval`, `eval/archive_old/`, `eval/__pycache__/`, and `backend/.coverage` (with `!/eval/env/` so `eval/env/` is tracked); removed whole-`eval` ignore and absolute Windows path.")
    lines.append("- Pre-commit secret scan across all added harness/plan/lock files: **0 secret matches**.")
    lines.append(f"- `meeting-bot/auth/README.md`: restored via `git restore meeting-bot/auth/README.md` (git history showed it was added/updated in commits `f244bcdf`, `58be4380`, `4d87e421` and never intentionally removed).")
    lines.append("- Legacy scripts (`benchmark_twice.py`, `build_golden.py`, `common.py`, `eval_load.py`, `eval_pipeline.py`, `eval_rag.py`, `generate_report.py`, `pool_test.py`, `rate_limit_test.py`, `run_all.sh`, `run_code_quality.py`) moved to `eval/archive_old/` with `eval/archive_old/README.md`.")
    lines.append("")

    lines.append("### A2. Proxy Handling & Container Egress")
    lines.append("")
    lines.append("- Created `eval/env/set_eval_env.ps1` and `eval/env/set_eval_env.sh` setting `NO_PROXY=127.0.0.1,localhost,::1`.")
    lines.append("- **Container proxy check** (`a2_container_proxy_check.json`):")
    lines.append("")
    lines.append("| Service | Proxy Env Vars | Direct Egress Statuses |")
    lines.append("|---|---|---|")
    for svc, sinfo in (c_proxy.get("services") or {}).items():
        eg = {k: v.get("status", v.get("error")) for k, v in (sinfo.get("egress") or {}).items()}
        lines.append(f"| `{svc}` | `{json.dumps(sinfo.get('proxy_env', {}))}` | `{json.dumps(eg)}` |")
    lines.append("")
    lines.append("- **0-01 Network RTT Comparison (100 requests/host, linear interpolation):**")
    lines.append("")
    lines.append("| Host | Mode | Min (ms) | p50 (ms) | p95 (ms) | Max (ms) | Failures | Raw CSV |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for label in ("supabase", "gemini", "groq", "jina", "sarvam"):
        hp = (rtt_proxy.get("hosts") or {}).get(label, {})
        hd = (rtt_direct.get("hosts") or {}).get(label, {})
        lines.append(
            f"| `{label}` | measured_through_proxy | {hp.get('min_ms')} | {hp.get('p50_ms')} | {hp.get('p95_ms')} | {hp.get('max_ms')} | {hp.get('failures')} | `0-01_network_rtt_proxy.csv` |"
        )
        lines.append(
            f"| `{label}` | direct_egress | {hd.get('min_ms')} | {hd.get('p50_ms')} | {hd.get('p95_ms')} | {hd.get('max_ms')} | {hd.get('failures')} | `0-01_network_rtt_direct.csv` |"
        )
    lines.append("")

    lines.append("### A3. Environment Safety Checks")
    lines.append("")
    lines.append("> [!WARNING]")
    lines.append(
        f"> **SHARED REMOTE SUPABASE CONTAINS REAL-LOOKING USER DATA:** Project ref `{supa.get('supabase_project_ref')}` holds "
        f"**{supa.get('users_count')}** rows in `users` (email domains: `{json.dumps(supa.get('email_domains'))}`, plans: `{json.dumps(supa.get('plans'))}`) "
        f"and **{supa.get('meetings_count')}** rows in `meetings`. Per A3 safety rules and Rule 6, **no users were seeded or modified**. "
        f"Provision a dedicated dev/eval Supabase project before running Phases 2–10 write/seed workloads."
    )
    lines.append("")
    lines.append(f"- Recorded `eval/env/eval_users.json` (`team`: `2914d2d2-ae01-47cf-a367-05e8817f9217`; `pro`: `null`, `free`: `null`).")
    lines.append(f"- **Windows Time service (`net start w32time`):** Denied (`System error 5: Access is denied`, `w32tm /query /status` exit `{t_sync.get('status_exit_code')}`: `{t_sync.get('status_output')}`). Requires elevated Administrator PowerShell.")
    lines.append("")

    lines.append("### A4. Harness-Only Cost Calculation (`eval/harness/cost.py` & `eval/data/prices.json`)")
    lines.append("")
    with_filt = cost_sum.get("with_eval_cutoff_and_user_filter") or {}
    all_rows = cost_sum.get("all_existing_rows_summary") or {}
    lines.append(f"- `eval/data/prices.json` created with `price: null` and `source_url: null` for all 6 provider/model entries (`price_table_version={with_filt.get('price_table_version')}`).")
    lines.append(f"- `compute_row_cost_usd` on null-priced entry returned: `{cost_sum.get('sample_null_price_result')}`.")
    lines.append(
        f"- Using `EVAL_COST_CUTOFF={with_filt.get('cutoff')}` and `eval_user_filter={with_filt.get('eval_user_filter')}`: "
        f"`{with_filt.get('total_rows')}` existing `ai_usage_events` rows -> `{ (with_filt.get('excluded') or {}).get('before_cutoff') }` excluded before cutoff "
        f"(breakdown: `failed_outcome={((with_filt.get('excluded') or {}).get('before_cutoff_breakdown') or {}).get('failed_outcome')}`, "
        f"`null_units={((with_filt.get('excluded') or {}).get('before_cutoff_breakdown') or {}).get('null_units')}`, "
        f"`db_usd_zero_or_null={((with_filt.get('excluded') or {}).get('before_cutoff_breakdown') or {}).get('db_usd_zero_or_null')}`), "
        f"`included_rows={with_filt.get('included_rows')}`, `total_usd={with_filt.get('total_usd')}`."
    )
    lines.append(
        f"- Without cutoff (for auditing legacy rows): `{all_rows.get('total_rows')}` total -> `{(all_rows.get('excluded') or {}).get('failed_outcome_after_cutoff')}` `failed` excluded (`{(all_rows.get('excluded') or {}).get('null_units_after_cutoff')}` with NULL units), `{all_rows.get('included_rows')}` usable rows -> `{all_rows.get('computed_na_rows')}` returned `N/A` (null prices)."
    )
    lines.append("")

    # 3. Phase 1 metrics Q-01 to Q-13
    lines.append("## 3. Phase 1 Metrics (`Q-01` to `Q-13`)")
    lines.append("")
    lines.append("### Summary Table (`Q-01` to `Q-13`)")
    lines.append("")
    lines.append("| Metric | Value | n / Runs | Command | Raw Artifact | Notes |")
    lines.append("|---|---|---|---|---|---|")

    b2_runs = b2.get("runs") or []
    r1 = b2_runs[0] if b2_runs else {}
    r1_j = r1.get("junit") or {}
    r1_c = r1.get("coverage_totals") or {}
    b3_runs = b3.get("runs_with_no_proxy") or []
    b3_r1 = b3_runs[0] if b3_runs else {}
    q06 = b2.get("q06_flake_analysis") or {}
    durs = [r.get("wall_seconds") for r in b2_runs]
    q11_steps = {s["step"]: s for s in (q11.get("steps") or [])}
    sloc = q12_q13.get("q13_code_size") or {}
    pyr = q12_q13.get("q12_test_pyramid") or {}

    lines.append(
        f"| **Q-01** Backend tests (`origin/main`) | `{r1_j.get('collected')} collected, {r1_j.get('passed')} passed, {r1_j.get('failed')} failed, {r1_j.get('skipped')} skipped` | 3 runs (identical) | `pytest --cov=app --cov-branch --junitxml=... --durations=20` | `backend_run1..3.xml` | `eval/phase0` separate count: `742 passed, 0 failed, 0 skipped` (adds 3 DB pool tests) |"
    )
    lines.append(
        f"| **Q-02** Recorder tests (`NO_PROXY`) | `{b3_r1.get('passed')} passed, {b3_r1.get('failed')} failed, {b3_r1.get('skipped')} skipped` (of {b3_r1.get('tests')}) | 3 runs (identical) | `NO_PROXY=127.0.0.1,localhost,::1 node --test` | `recorder_run1..3_noproxy.log` | Without `NO_PROXY`: `59 passed, 3 failed` (`recorder_run_with_shell_proxy.log`) |"
    )
    lines.append(
        f"| **Q-03** Backend line & branch coverage | Line `{r1_c.get('line_pct')}%` (`{r1_c.get('covered_lines')}/{r1_c.get('num_statements')}`), Branch `{r1_c.get('branch_pct')}%` (`{r1_c.get('covered_branches')}/{r1_c.get('num_branches')}`), Combined `{r1_c.get('combined_pct')}%` | 3 runs (identical) | `pytest --cov=app --cov-branch --cov-report=json:...` | `backend_run1..3_cov.json` | — |"
    )
    q04_count = sum(len(mods or {}) for mods in (b2.get("q04_critical_modules_run1") or {}).values())
    lines.append(
        f"| **Q-04** Critical module coverage | See per-file table below | 1 (all 3 runs identical) | Same as Q-03 | `b2_backend_tests_summary.json` | {q04_count} modules mapped across {len(b2.get('q04_critical_modules_run1') or {})} critical areas |"
    )
    lines.append(
        f"| **Q-05** Lowest-coverage files | Lowest: `app/api/calendar.py` (`36.97%` line / `5.56%` branch) | 1 (top 10 listed below) | Same as Q-03 | `b2_backend_tests_summary.json` | Excludes 0-statement `__init__.py` |"
    )
    lines.append(
        f"| **Q-06** Flake rate | `{q06.get('flake_rate')}` (`{q06.get('flaky_count')}/{q06.get('total_unique_tests')}` tests differed) | 3 runs | JUnit XML cross-run diff | `b2_backend_tests_summary.json` | 0 flaky tests |"
    )
    lines.append(
        f"| **Q-07** Suite duration & 20 slowest | Run walls: `{durs}` s (JUnit test sums: `{[r['junit']['duration_s'] for r in b2_runs]}` s) | 3 runs | `pytest --durations=20` | `backend_run1..3.log` | See top 20 slowest table below |"
    )
    lines.append(
        f"| **Q-08** CI gate proof | `{q08.get('status_summary', q08.get('conclusion', 'N/A'))}` (PR #{q08.get('pr_number', 'N/A')}) | 1 CI run | `gh pr create --draft` on `eval/ci-gate-proof` | `q08_ci_gate_proof.json` | `{q08.get('url', 'N/A')}` |"
    )
    lines.append(
        f"| **Q-09** CI lint & type errors | `N/A` | N/A | Inspected `.github/workflows/ci.yml` | `q09_lint_typecheck.json` | `ci.yml` runs no lint or type-check commands |"
    )
    pip_req = (q10.get("pip_audit") or {}).get("requirements.txt") or {}
    npm_bot = ((q10.get("npm_audit") or {}).get("meeting-bot") or {}).get("vulnerabilities_by_severity") or {}
    npm_fe = ((q10.get("npm_audit") or {}).get("frontend") or {}).get("vulnerabilities_by_severity") or {}
    lines.append(
        f"| **Q-10** Dependency vulnerabilities | `pip-audit`: `{pip_req.get('vulnerabilities_total')}` (`pyjwt==2.13.0`); `meeting-bot`: `{npm_bot.get('total')}` (1 crit, 3 high, 2 mod); `frontend`: `{npm_fe.get('total')}` (5 high, 1 mod) | 1 scan per manifest | `pip-audit -r ...`, `npm audit --json` | `q10_dependency_audits.json` | No upgrades performed |"
    )
    up1 = q11_steps.get("upgrade_head_from_empty") or {}
    down1 = q11_steps.get("downgrade_base") or {}
    lines.append(
        f"| **Q-11** Alembic migrations (throwaway DB) | `upgrade head` FAILED at `e6a4d8f0b2c1` (`{up1.get('duration_s')} s`, exit `{up1.get('exit_code')}`); `downgrade base` exit `{down1.get('exit_code')}` (`{down1.get('duration_s')} s`) | 1 local throwaway container | `alembic upgrade head` / `downgrade base` | `q11_migrations.json` | Fails on `schema \"auth\" does not exist` in `e6a4d8f0b2c1_enable_rls_and_policies.py` |"
    )
    be_pyr = pyr.get("backend") or {}
    mb_pyr = pyr.get("meeting-bot") or {}
    lines.append(
        f"| **Q-12** Test pyramid | Backend: `{be_pyr.get('unit_test_functions')}` unit funcs ({be_pyr.get('unit_files')} files) vs `{be_pyr.get('integration_test_functions')}` integration funcs ({be_pyr.get('integration_files')} files); Recorder: `{mb_pyr.get('unit_test_cases')}` unit vs `{mb_pyr.get('integration_test_cases')}` integration | static scan | `phase1_scans_and_stats.py` | `q12_q13_structure.json` | Parametrized expansions yield 739 backend / 62 recorder collected cases |"
    )
    lines.append(
        f"| **Q-13** Code size (source vs test) | Backend: `{ (sloc.get('backend') or {}).get('source_lines') }` src / `{ (sloc.get('backend') or {}).get('test_lines') }` test (`ratio={ (sloc.get('backend') or {}).get('test_to_source_ratio') }`); Recorder: `{ (sloc.get('meeting-bot') or {}).get('source_lines') }` / `{ (sloc.get('meeting-bot') or {}).get('test_lines') }`; Frontend: `{ (sloc.get('frontend') or {}).get('source_lines') }` / `0` | static scan | `phase1_scans_and_stats.py` | `q12_q13_structure.json` | Excludes `venv`, `node_modules`, `dist`, `recordings`, lock files |"
    )
    lines.append("")

    # Q-01 & Q-03 per-run details
    lines.append("### Q-01, Q-03, Q-07: Backend 3-Run Breakdown (`origin/main` @ `" + meta["main_sha"] + "`)")
    lines.append("")
    lines.append("| Run | Collected | Passed | Failed | Skipped | Wall (s) | JUnit Sum (s) | Line Cov % | Branch Cov % | Combined Cov % |")
    lines.append("|---|---|---|---|---|---|---|---|---|---|")
    for r in b2_runs:
        j = r["junit"]
        c = r["coverage_totals"]
        lines.append(
            f"| {r['run']} | {j['collected']} | {j['passed']} | {j['failed']} | {j['skipped']} | {r['wall_seconds']} | {j['duration_s']} | {c['line_pct']}% | {c['branch_pct']}% | {c['combined_pct']}% |"
        )
    lines.append("")
    lines.append(f"- Separate `eval/phase0` (`{meta['eval_phase0_sha']}`) run in Phase 0: `742 passed, 0 failed, 0 skipped` (includes 3 extra tests in `backend/tests/test_eval_db_pool_metrics.py`), statement/line `87.54%`, branch `77.07%`.")
    lines.append("")

    # Q-02 per-run details + proxy failure explanation
    lines.append("### Q-02: Recorder 3-Run Breakdown & Proxy Findings")
    lines.append("")
    lines.append("| Run | Mode | Tests | Passed | Failed | Skipped | Wall (s) | Raw Log |")
    lines.append("|---|---|---|---|---|---|---|---|")
    for r in b3_runs:
        lines.append(
            f"| {r['run']} | `NO_PROXY=127.0.0.1,localhost,::1` | {r['tests']} | {r['passed']} | {r['failed']} | {r['skipped']} | {r['wall_seconds']} | `{r['log_file']}` |"
        )
    np_run = b3.get("run_without_no_proxy") or {}
    lines.append(
        f"| 1 (extra) | Without `NO_PROXY` (`HTTP_PROXY` active) | {np_run.get('tests')} | {np_run.get('passed')} | {np_run.get('failed')} | {np_run.get('skipped')} | {np_run.get('wall_seconds')} | `{np_run.get('log_file')}` |"
    )
    lines.append("")
    lines.append(
        "- **Why 3 tests fail when `HTTP_PROXY` is set without `NO_PROXY`:** `meeting-bot/test/lifecycle.failure-reporting.test.js` starts an ephemeral local HTTP server on `127.0.0.1:<port>` and sets `BACKEND_WEBHOOK_URL=http://127.0.0.1:<port>/webhooks/recording-complete`. Axios honours `HTTP_PROXY` by default, sending loopback webhook requests to the proxy, which rejects arbitrary localhost ports with HTTP 400; `notifyBackend` retries with backoff until the test's 5s timeout fires (`lifecycle did not finish within 5s`). **Suggested fix (not applied):** pass `proxy: false` in Axios when the target host is loopback (`127.0.0.1`/`localhost`) or set `NO_PROXY=127.0.0.1,localhost,::1` in `meeting-bot/package.json` test script."
    )
    lines.append("")

    # Q-04 critical modules
    lines.append("### Q-04: Critical Module Coverage (Run 1)")
    lines.append("")
    lines.append("| Area | Module | Statements | Covered Lines | Line % | Branches | Covered Branches | Branch % | Combined % |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for area, mods in (b2.get("q04_critical_modules_run1") or {}).items():
        for mod, m in (mods or {}).items():
            if not m:
                lines.append(f"| `{area}` | `{mod}` | N/A | N/A | N/A | N/A | N/A | N/A | N/A |")
            else:
                lines.append(
                    f"| `{area}` | `{mod}` | {m['num_statements']} | {m['covered_lines']} | {m['line_pct']}% | {m['num_branches']} | {m['covered_branches']} | {m['branch_pct']}% | {m['combined_pct']}% |"
                )
    lines.append("")

    # Q-05 lowest 10
    lines.append("### Q-05: 10 Lowest-Coverage Backend Files (Run 1)")
    lines.append("")
    lines.append("| File | Statements | Missing Lines | Line % | Branches | Branch % | Combined % |")
    lines.append("|---|---|---|---|---|---|---|")
    for item in b2.get("q05_lowest_10_files_run1") or []:
        bp = f"{item['branch_pct']}%" if item["branch_pct"] is not None else "N/A"
        lines.append(
            f"| `{item['file']}` | {item['num_statements']} | {item['missing_lines']} | {item['line_pct']}% | {item['num_branches']} | {bp} | {item['combined_pct']}% |"
        )
    lines.append("")

    # Q-07 20 slowest tests (Run 1)
    lines.append("### Q-07: 20 Slowest Backend Tests (Run 1)")
    lines.append("")
    lines.append("| Rank | Test ID | Duration (s) |")
    lines.append("|---|---|---|")
    for idx, t in enumerate(r1_j.get("top20_slowest") or [], 1):
        lines.append(f"| {idx} | `{t['test_id']}` | {t['duration_s']} |")
    lines.append("")

    # Q-08 CI gate proof
    lines.append("### Q-08: CI Skip-Gate Proof & Mechanism")
    lines.append("")
    lines.append(
        "- **How `.github/workflows/ci.yml` fails on skipped tests:**\n"
        "  1. **Backend:** `ci.yml` sets `PYTEST_REQUIRE_NO_SKIPS: '1'` when running `python -m pytest -q`. In `backend/tests/conftest.py`, `pytest_runtest_logreport` records every skipped test into `_skipped_in_this_run`, and `pytest_sessionfinish(trylast=True)` prints the skipped node IDs and sets `session.exitstatus = pytest.ExitCode.TESTS_FAILED`.\n"
        "  2. **Recorder:** `ci.yml` runs `npm test 2>&1 | tee \"$RUNNER_TEMP/node-test.txt\"` and asserts `grep -qE '^# skipped 0$' \"$RUNNER_TEMP/node-test.txt\"`, exiting `1` if any test was skipped."
    )
    lines.append(f"- **Throwaway branch experiment:** Branch `eval/ci-gate-proof` (draft PR `#{q08.get('pr_number', 'N/A')}`, commit `{q08.get('headSha', 'N/A')}`) -> Run `{q08.get('databaseId', 'N/A')}`: `{q08.get('url', 'N/A')}` -> conclusion: **`{q08.get('conclusion', 'N/A')}`** (PR closed and branch deleted locally & remotely afterwards).")
    lines.append("")

    # B5 Secrets scan & history
    lines.append("### B5: Secrets Scan & Git History Check")
    lines.append("")
    lines.append(f"- **Working tree / history scanner (`gitleaks`/`trufflehog`):** **{b5_sec.get('scan_status')}** — {b5_sec.get('reason', '')}")
    lines.append("- **Historical auth file check (`b5_git_auth_history.txt`):** Previously committed auth files detected in git history:")
    for hline in b5_sec.get("auth_file_history_lines") or []:
        lines.append(f"  - `{hline}`")
    lines.append("- **Action required:** Because `meeting-bot/auth.json` exists in git history (`07294a1aef5bced106b7c72efb58f4a3511d2b2d`), confirm those bot Google/Zoom credentials have been rotated.")
    lines.append("")

    # 4. Blockers & Decisions
    lines.append("## 4. Blockers & Manual Actions")
    lines.append("")
    lines.append("- **BLOCKED (`B5` secret scan):** `gitleaks` / `trufflehog` not installed (`winget install Gitleaks.Gitleaks`).")
    lines.append("- **BLOCKED (`A3` Pro user & Supabase seeding):** Shared Supabase `lyejogxoqlpskvhrlwcg` holds real-looking Gmail users; no writes allowed under Rule 6 / A3.")
    lines.append("- **BLOCKED (`A3` time sync):** `net start w32time` failed with `Access is denied` (requires Administrator PowerShell).")
    lines.append("- **FAIL (`Q-11` empty-DB migrations):** `alembic upgrade head` fails on plain `pgvector/pgvector:pg18` at `e6a4d8f0b2c1_enable_rls_and_policies.py` because Supabase's `auth` schema (`auth.uid()`) does not exist.")
    lines.append("- **UNPOPULATED (`A4` `prices.json`):** Provider unit prices remain `null` until verified against official pricing pages; `cost.py` returns `N/A`.")
    lines.append("")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate phase1_report.md from raw run artifacts.")
    parser.add_argument("--closeout-dir", required=True)
    parser.add_argument("--phase1-dir", required=True)
    parser.add_argument("--main-sha", required=True)
    parser.add_argument("--eval-phase0-sha", required=True)
    args = parser.parse_args()

    closeout_dir = Path(args.closeout_dir)
    phase1_dir = Path(args.phase1_dir)
    md = generate_report(
        closeout_dir,
        phase1_dir,
        {"main_sha": args.main_sha, "eval_phase0_sha": args.eval_phase0_sha},
    )
    out = phase1_dir / "phase1_report.md"
    out.write_text(md, encoding="utf-8")
    print(f"Wrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
