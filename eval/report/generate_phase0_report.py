"""Generate phase0_report.md purely from raw artifacts in a Phase 0 run folder."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any


def _load_json(path: Path) -> Any:
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _fmt(val: Any, suffix: str = "") -> str:
    if val is None:
        return "N/A"
    return f"{val}{suffix}"


def generate_report(run_dir: Path) -> str:
    env = _load_json(run_dir / "env.json") or {}
    preflight = _load_json(run_dir / "preflight.json") or {}
    rtt = _load_json(run_dir / "0-01_network_rtt_summary.json") or {}
    stats = _load_json(run_dir / "0-02_docker_stats_summary.json") or {}
    health = _load_json(run_dir / "0-03_health_latency_summary.json") or {}
    quotas = _load_json(run_dir / "0-04_provider_quotas.json") or {}
    dlock = _load_json(run_dir / "0-05_datasets_lock.json") or {}
    instr = _load_json(run_dir / "instrumentation_fixes.json") or {}
    tests = _load_json(run_dir / "test_safety_check.json") or {}

    git = env.get("git", {})
    os_info = env.get("os", {})
    cpu = env.get("cpu", {})
    ram = env.get("ram", {})
    docker_v = env.get("docker_versions", {})
    runtimes = env.get("runtimes", {})
    ai_tasks = (env.get("ai_config") or {}).get("tasks", {})
    flags = (env.get("ai_config") or {}).get("runtime_flags", {})
    containers = env.get("containers") or {}

    lines: list[str] = []
    lines.append(f"# MeetIQ Phase 0 Benchmark Report")
    lines.append("")
    lines.append(f"- **Run directory:** `{run_dir.as_posix()}`")
    lines.append(f"- **Date / Timezone:** {env.get('timestamp_local', 'N/A')} ({env.get('timezone', 'N/A')} {env.get('utc_offset', '')})")
    lines.append(f"- **Git:** `{git.get('branch', 'N/A')}` @ `{git.get('sha', 'N/A')}` (dirty={git.get('dirty', 'N/A')})")
    lines.append("- **Percentile method:** Linear interpolation (`numpy.percentile` default, `method=\"linear\"`) across all latency summaries.")
    lines.append("")

    # 1. Environment
    lines.append("## 1. Environment")
    lines.append("")
    lines.append("| Property | Value |")
    lines.append("|---|---|")
    lines.append(f"| Named Environment | `{env.get('environment_name', 'N/A')}` |")
    lines.append(f"| OS | {os_info.get('platform', 'N/A')} |")
    lines.append(f"| CPU | {cpu.get('model', 'N/A')} ({cpu.get('physical_cores', 'N/A')} physical / {cpu.get('logical_cores', 'N/A')} logical cores) |")
    lines.append(f"| RAM | {_fmt(ram.get('total_gb'), ' GB')} ({_fmt(ram.get('total_bytes'), ' bytes')}) |")
    lines.append(f"| Docker / Compose | {docker_v.get('docker', 'N/A')} / {docker_v.get('docker_compose', 'N/A')} |")
    lines.append(f"| Docker Resource Limits Set | {env.get('docker_resource_limits_set', 'N/A')} |")
    lines.append(f"| Python (host / venv / backend container) | {runtimes.get('python_host', 'N/A')} / {runtimes.get('python_backend_venv', 'N/A')} / {runtimes.get('python_backend_container', 'N/A')} |")
    lines.append(f"| Node (host / meeting-bot container) | {runtimes.get('node_host', 'N/A')} / {runtimes.get('node_meeting_bot_container', 'N/A')} |")
    lines.append(f"| Runtime Flags | `ENVIRONMENT={flags.get('environment')}`, `TRANSCRIPTION_USE_QUEUE={flags.get('transcription_use_queue')}`, `BOT_DISPATCH_USE_QUEUE={flags.get('bot_dispatch_use_queue')}`, `RATE_LIMIT_ENABLED={flags.get('rate_limit_enabled')}`, `JWT_LOCAL_VERIFICATION_ENABLED={flags.get('jwt_local_verification_enabled')}`, `DB_POOL_SIZE={flags.get('db_pool_size')}`, `DB_MAX_OVERFLOW={flags.get('db_max_overflow')}`, `EVAL_METRICS_ENABLED={flags.get('eval_metrics_enabled')}` |")
    lines.append("")

    lines.append("### Containers & Image Digests")
    lines.append("")
    lines.append("| Service | Container | State | Image ID | Repo Digests | Ports | Memory / CPU Limits |")
    lines.append("|---|---|---|---|---|---|---|")
    for svc, cinfo in sorted(containers.items()):
        limits = cinfo.get("resource_limits") or {}
        digests = ", ".join(cinfo.get("repo_digests") or []) or "none (local build)"
        ports = ", ".join(f"{k}->{','.join(v) if v else 'internal'}" for k, v in (cinfo.get("ports") or {}).items()) or "none"
        lines.append(
            f"| `{svc}` | `{cinfo.get('container_name')}` | {cinfo.get('status')} | `{cinfo.get('image_id', '')[:24]}` | `{digests}` | {ports} | mem={limits.get('memory_bytes')}B, nano_cpus={limits.get('nano_cpus')}, shm={limits.get('shm_size_bytes')}B |"
        )
    lines.append("")

    lines.append("### Configured AI Models (from config; no keys)")
    lines.append("")
    lines.append("| Task | Primary Provider & Model | Fallback Provider & Model |")
    lines.append("|---|---|---|")
    t_cfg = ai_tasks.get("transcription") or {}
    s_cfg = ai_tasks.get("summary") or {}
    e_cfg = ai_tasks.get("embeddings") or {}
    c_cfg = ai_tasks.get("chat") or {}
    lines.append(f"| Transcription | `{(t_cfg.get('primary') or {}).get('provider')}` / `{(t_cfg.get('primary') or {}).get('model')}` | `{(t_cfg.get('fallback') or {}).get('provider')}` / stt=`{(t_cfg.get('fallback') or {}).get('stt_model')}`, analysis=`{(t_cfg.get('fallback') or {}).get('analysis_chat_model')}` |")
    lines.append(f"| Summary | `{(s_cfg.get('primary') or {}).get('provider')}` / `{(s_cfg.get('primary') or {}).get('model')}` | `{(s_cfg.get('fallback') or {}).get('provider')}` / `{(s_cfg.get('fallback') or {}).get('model')}` |")
    lines.append(f"| Embeddings | `{(e_cfg.get('primary') or {}).get('provider')}` / `{(e_cfg.get('primary') or {}).get('model')}` ({(e_cfg.get('primary') or {}).get('dimensions')}d) | `{(e_cfg.get('fallback') or {}).get('provider')}` / `{(e_cfg.get('fallback') or {}).get('model')}` ({(e_cfg.get('fallback') or {}).get('dimensions')}d) |")
    lines.append(f"| Chat | `{(c_cfg.get('primary') or {}).get('provider')}` / `{(c_cfg.get('primary') or {}).get('model')}` | `{(c_cfg.get('fallback') or {}).get('provider')}` / `{(c_cfg.get('fallback') or {}).get('model')}` |")
    lines.append("")

    # 2. Pre-flight results
    lines.append("## 2. Pre-flight Results")
    lines.append("")
    lines.append("| Check | Status | Details |")
    lines.append("|---|---|---|")
    for chk in preflight.get("checks", []):
        lines.append(f"| `{chk.get('check')}` | **{chk.get('status')}** | {chk.get('reason')} |")
    lines.append("")

    # Sub-tables for AI provider health and tools
    ai_chk = next((c for c in preflight.get("checks", []) if c.get("check") == "ai_providers"), None)
    if ai_chk:
        lines.append("### Pre-flight: AI Provider Keys & Health Calls")
        lines.append("")
        lines.append("| Provider | Key Status | Status | HTTP | Rate-Limit / Request Headers |")
        lines.append("|---|---|---|---|---|")
        for pname, pinfo in (ai_chk.get("providers") or {}).items():
            lines.append(f"| `{pname}` | {pinfo.get('key_status')} | **{pinfo.get('status')}** | {_fmt(pinfo.get('http_status'))} | `{json.dumps(pinfo.get('rate_limit_headers', {}))}` |")
        lines.append("")

    tool_chk = next((c for c in preflight.get("checks", []) if c.get("check") == "tools"), None)
    if tool_chk:
        lines.append("### Pre-flight: Tools Inventory")
        lines.append("")
        lines.append("| Tool | Status | Location / Version | Install Command (if missing) |")
        lines.append("|---|---|---|---|")
        for tname, tinfo in (tool_chk.get("tools") or {}).items():
            loc = tinfo.get("path") or tinfo.get("location") or tinfo.get("version") or ("locust" if tinfo.get("locust_installed") else "") or "—"
            cmd = f"`{tinfo['install_cmd']}`" if tinfo.get("install_cmd") else "—"
            lines.append(f"| `{tname}` | **{tinfo.get('status')}** | {loc} | {cmd} |")
        lines.append("")

    # 3. Baselines 0-01 to 0-05
    lines.append("## 3. Baselines (0-01 to 0-05)")
    lines.append("")

    lines.append("### 0-01: Network RTT (100 timed HTTPS requests per host)")
    lines.append("")
    lines.append(f"- Raw artifact: `{ (run_dir / '0-01_network_rtt.csv').as_posix() }`")
    lines.append(f"- HTTPS proxy active during measurement: `{rtt.get('https_proxy_active')}`")
    lines.append(f"- Percentile method: `{rtt.get('percentile_method', 'N/A')}`")
    lines.append("")
    lines.append("| Target | Host | n | Failures | Min (ms) | p50 (ms) | p95 (ms) | Max (ms) | Status Counts |")
    lines.append("|---|---|---|---|---|---|---|---|---|")
    for label, hinfo in (rtt.get("hosts") or {}).items():
        if hinfo.get("status") == "N/A":
            lines.append(f"| `{label}` | N/A | 0 | N/A | N/A | N/A | N/A | N/A | {hinfo.get('reason')} |")
        else:
            lines.append(
                f"| `{label}` | `{hinfo.get('host')}` | {hinfo.get('n')} | {hinfo.get('failures')} | "
                f"{_fmt(hinfo.get('min_ms'))} | {_fmt(hinfo.get('p50_ms'))} | {_fmt(hinfo.get('p95_ms'))} | {_fmt(hinfo.get('max_ms'))} | `{json.dumps(hinfo.get('status_counts', {}))}` |"
            )
    lines.append("")

    lines.append("### 0-02: Idle Container Resource Usage (`docker stats`, 5 min / 1s interval)")
    lines.append("")
    lines.append(f"- Raw artifact: `{ (run_dir / '0-02_docker_stats.csv').as_posix() }`")
    lines.append(f"- Actual duration: {_fmt(stats.get('actual_duration_seconds'), ' s')} across {stats.get('sample_rounds', 'N/A')} sample rounds")
    lines.append("")
    lines.append("| Container | Samples | Mean CPU % | Peak CPU % | Mean Mem (MB) | Peak Mem (MB) |")
    lines.append("|---|---|---|---|---|---|")
    for cname, cstats in sorted((stats.get("containers") or {}).items()):
        lines.append(
            f"| `{cname}` | {cstats.get('samples')} | {cstats.get('cpu_mean_pct')} | {cstats.get('cpu_peak_pct')} | {cstats.get('mem_mean_mb')} | {cstats.get('mem_peak_mb')} |"
        )
    lines.append("")

    lines.append("### 0-03: Empty-system Health Latency (`GET /health`, 15 warm-ups + 200 serial)")
    lines.append("")
    lines.append(f"- Raw artifact: `{ (run_dir / '0-03_health_latency.csv').as_posix() }`")
    lines.append(f"- Target: `{health.get('url', 'N/A')}` | Warm-ups: {health.get('warmup_requests', 'N/A')} | Measured: {health.get('measured_requests', 'N/A')} | Errors: {health.get('errors', 'N/A')}")
    lines.append("")
    lines.append("| Min (ms) | p50 (ms) | p95 (ms) | p99 (ms) | Max (ms) |")
    lines.append("|---|---|---|---|---|")
    lines.append(
        f"| {_fmt(health.get('min_ms'))} | {_fmt(health.get('p50_ms'))} | {_fmt(health.get('p95_ms'))} | {_fmt(health.get('p99_ms'))} | {_fmt(health.get('max_ms'))} |"
    )
    lines.append("")

    lines.append("### 0-04: Provider Quotas and Rate Limits")
    lines.append("")
    lines.append(f"- Raw artifact: `{ (run_dir / '0-04_provider_quotas.json').as_posix() }`")
    lines.append("")
    lines.append("| Provider | Probe | HTTP | Rate-Limit Headers Observed | Tier / Quotas / Spend Cap |")
    lines.append("|---|---|---|---|---|")
    for pname, qinfo in (quotas.get("providers") or {}).items():
        if qinfo.get("status") == "N/A":
            lines.append(f"| `{pname}` | N/A | N/A | N/A | {qinfo.get('reason')} |")
        else:
            lines.append(
                f"| `{pname}` | `{qinfo.get('probe')}` | {qinfo.get('http_status')} | `{json.dumps(qinfo.get('rate_limit_headers', {}))}` | {qinfo.get('tier_and_quotas')} |"
            )
    lines.append("")

    lines.append("### 0-05: Dataset & Audio SHA-256 Lock (`eval/data/datasets.lock`)")
    lines.append("")
    lines.append(f"- Raw artifacts: `eval/data/datasets.lock` and `{ (run_dir / '0-05_datasets_lock.json').as_posix() }`")
    lines.append(f"- Total files hashed: {dlock.get('file_count', 'N/A')}")
    lines.append("")
    lines.append("| File | Bytes | SHA-256 |")
    lines.append("|---|---|---|")
    for entry in dlock.get("files") or []:
        lines.append(f"| `{entry.get('path')}` | {entry.get('bytes')} | `{entry.get('sha256')}` |")
    lines.append("")

    # 4. Instrumentation fixes
    lines.append("## 4. Instrumentation Fixes (Step 5, branch `eval/phase0`)")
    lines.append("")
    lines.append("| Item | Status | Commit SHA | Proof / Finding |")
    lines.append("|---|---|---|---|")
    for item in instr.get("items") or []:
        lines.append(f"| {item.get('item')} | **{item.get('status')}** | `{item.get('commit_sha') or 'N/A'}` | {item.get('proof')} |")
    lines.append("")
    for item in instr.get("items") or []:
        if item.get("status") == "NEEDS DECISION":
            lines.append(f"### Decision Needed: {item.get('item')}")
            lines.append("")
            lines.append(item.get("decision_details", ""))
            lines.append("")

    # 5. Test safety check
    lines.append("## 5. Test Safety Check (Step 6)")
    lines.append("")
    lines.append("| Suite | Command | Passed | Failed | Skipped | Coverage | Raw Log |")
    lines.append("|---|---|---|---|---|---|---|")
    for suite in tests.get("suites") or []:
        lines.append(
            f"| {suite.get('name')} | `{suite.get('command')}` | {suite.get('passed')} | {suite.get('failed')} | {suite.get('skipped')} | {suite.get('coverage', 'N/A')} | `{suite.get('raw_log')}` |"
        )
    lines.append("")
    for suite in tests.get("suites") or []:
        if suite.get("failures_or_skips_detail"):
            lines.append(f"- **{suite.get('name')} details:** {suite.get('failures_or_skips_detail')}")
    lines.append("")

    # 6. Blockers and decisions needed
    lines.append("## 6. Blockers and Decisions Needed")
    lines.append("")
    blockers = tests.get("blockers_and_decisions") or instr.get("blockers_and_decisions") or []
    for b in blockers:
        lines.append(f"- {b}")
    lines.append("")

    # 7. Limitations of this environment
    lines.append("## 7. Limitations of This Environment")
    lines.append("")
    lines.append("- **Windows 11 + Docker Desktop (WSL2):** Linux traffic-shaping tools (`tc netem`) cannot run natively on the Windows host; network fault injection in later phases must run inside a Linux container or via a proxy such as Toxiproxy.")
    lines.append("- **`docker stats` memory metric:** On Docker Desktop for Windows/WSL2, `MemUsage` reflects cgroup memory inside the Linux utility VM rather than bare-metal Linux host RSS.")
    lines.append("- **Same-host load generation:** Load scripts run on the same Windows host as Docker Compose (`localhost:8000`), sharing CPU, RAM, and Docker Desktop port-proxy loopback.")
    lines.append(f"- **Windows time sync (`w32tm`):** Service `w32tm` is not started (`0x80070426`), so cross-host clock drift is unverified.")
    lines.append(f"- **Outbound HTTPS proxy in agent shell:** `HTTPS_PROXY` was active (`{rtt.get('https_proxy_active')}`) during `0-01` external host pings; local `localhost:8000` checks in `0-03` explicitly disabled proxy env vars (`trust_env=False`).")
    lines.append("")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate phase0_report.md from raw run artifacts.")
    parser.add_argument("--run-dir", required=True, help="Path to eval/runs/<date>_phase0_<sha>")
    args = parser.parse_args()

    run_dir = Path(args.run_dir)
    md = generate_report(run_dir)
    out_path = run_dir / "phase0_report.md"
    out_path.write_text(md, encoding="utf-8")
    print(f"Wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
