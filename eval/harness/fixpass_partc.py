"""Part C BEFORE/AFTER benchmark & re-verification runner for fix/perf-reliability.

Switches SUT_DIR (E:\\meeting-recorder-bot) cleanly between BEFORE (origin/main SHA)
and AFTER (fix/perf-reliability SHA) in rotated rounds using the exact same Docker
container image (PyJWT 2.13.0) with ./backend bind-mounted.

Zero external AI calls; S1 invariant checked before and after every subcommand.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import psycopg

EVAL_ROOT = Path(__file__).resolve().parents[2]
SUT_DIR = Path(r"E:\meeting-recorder-bot")
sys.path.insert(0, str(EVAL_ROOT))

from eval.harness.auth import EvalTokenProvider
from eval.harness.load.collector import TelemetryCollector
from eval.harness.load.stats_utils import (
    bootstrap_median_ci,
    bootstrap_pct_change_ci,
    parse_k6_csv,
    summarize_telemetry,
)
from eval.harness.safety import (
    EVAL_USERS_PATH,
    check_no_active_meetings,
    compare_protected_snapshots,
    count_ai_usage_events,
    get_postgres_dsn,
    save_json,
    snapshot_protected_users,
)

K6_BIN = r"C:\Program Files\k6\k6.exe" if Path(r"C:\Program Files\k6\k6.exe").exists() else "k6"
K6_BASELINE_JS = EVAL_ROOT / "eval" / "harness" / "load" / "k6_baseline.js"
K6_STEP_JS = EVAL_ROOT / "eval" / "harness" / "load" / "k6_step_ladder.js"
COMPOSE_FIXPASS = str(EVAL_ROOT / "eval" / "docker-compose.fixpass.yml")
COMPOSE_DBDELAY = str(EVAL_ROOT / "eval" / "docker-compose.fixpass-dbdelay.yml")
COMPOSE_DISPATCH = str(EVAL_ROOT / "eval" / "docker-compose.fixpass-dispatch.yml")


def _git_sha(ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref], cwd=SUT_DIR, check=True, capture_output=True, text=True,
    ).stdout.strip()


def _container_started_at() -> str:
    return subprocess.run(
        ["docker", "inspect", "--format", "{{.State.StartedAt}}", "meeting-recorder-bot-backend-1"],
        cwd=SUT_DIR, capture_output=True, text=True, check=True,
    ).stdout.strip()


def _switch_and_warm(
    *,
    sha: str,
    label: str,
    compose_override: str,
    tok_warmup: str,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    subprocess.run(["git", "checkout", "--detach", sha], cwd=SUT_DIR, check=True, capture_output=True, text=True)
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", compose_override, "up", "-d"],
        cwd=SUT_DIR, env=env, check=True, capture_output=True, text=True, timeout=120,
    )
    subprocess.run(
        ["docker", "compose", "-f", "docker-compose.yml", "-f", compose_override, "restart", "backend"],
        cwd=SUT_DIR, env=env, check=True, capture_output=True, text=True, timeout=120,
    )
    with httpx.Client(trust_env=False, timeout=10.0) as c:
        for _ in range(120):
            try:
                r1 = c.get("http://127.0.0.1:8000/health")
                r2 = c.get("http://127.0.0.1:8000/debug/db-pool")
                if r1.status_code == 200 and r2.status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(0.5)
        else:
            raise RuntimeError(f"Backend not healthy after switching to {label} ({sha})")

        warm_ok = 0
        for _ in range(15):
            if c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {tok_warmup}"}).status_code == 200:
                warm_ok += 1

    return {
        "version": label,
        "sha": sha,
        "started_at": _container_started_at(),
        "warmup_requests": 15,
        "warmup_ok": warm_ok,
        "cache_state": "user_row_cache warmed (15 reqs) + JWKS cached",
    }


def _mint_user_token(user_id: str) -> str:
    prov = EvalTokenProvider(user_id=user_id, refresh_leeway_seconds=300)
    for attempt in range(8):
        try:
            tok = prov.get_token()
            time.sleep(0.2)
            return tok
        except Exception as exc:
            if "429" in str(exc) and attempt < 7:
                time.sleep(min(60, 15 * (attempt + 1)))
                continue
            raise
    raise RuntimeError(f"Failed minting token for {user_id}")


def _k6_baseline_run(
    *,
    out_dir: Path,
    tag: str,
    path: str,
    endpoint_label: str,
    tokens_payload: list[Any],
    warmup: int,
    samples: int,
    extra_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    csv_path = out_dir / "raw" / f"{tag}.csv"
    sum_path = out_dir / "raw" / f"{tag}_k6_summary.json"
    tmp_tok = out_dir / "raw" / f"_tmp_{tag}_tokens.json"
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_tok.write_text(json.dumps(tokens_payload), encoding="utf-8")

    env = os.environ.copy()
    env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
    env["K6_NO_USAGE_REPORT"] = "true"
    env["EVAL_BASE_URL"] = "http://127.0.0.1:8000"
    env["EVAL_PATH"] = path
    env["EVAL_METHOD"] = "GET"
    env["EVAL_ENDPOINT_LABEL"] = endpoint_label
    env["EVAL_WARMUP"] = str(warmup)
    env["EVAL_SAMPLES"] = str(samples)
    env["EVAL_TIMEOUT"] = "30s"
    env["EVAL_TOKENS_FILE"] = str(tmp_tok.resolve())
    if extra_headers:
        env["EVAL_HEADERS_JSON"] = json.dumps(extra_headers)

    try:
        proc = subprocess.run(
            [K6_BIN, "run", "--quiet", "--out", f"csv={csv_path}", "--summary-export", str(sum_path), str(K6_BASELINE_JS)],
            cwd=EVAL_ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=1800,
        )
    finally:
        if tmp_tok.exists():
            tmp_tok.unlink()

    parsed = parse_k6_csv(csv_path, phase_filter="measure")
    parsed["k6_exit_code"] = proc.returncode
    return parsed


def _measure_payload_bytes(tok_u1: str, mid_u1: str, tok_100: str, tok_1000: str) -> dict[str, Any]:
    endpoints = [
        ("GET /users/me", "/users/me", tok_u1),
        ("GET /meetings (40 rows)", "/meetings", tok_u1),
        ("GET /meetings (100 rows)", "/meetings", tok_100),
        ("GET /meetings (1000 rows)", "/meetings", tok_1000),
        ("GET /meetings/{id}", f"/meetings/{mid_u1}", tok_u1),
    ]
    out: dict[str, Any] = {}
    with httpx.Client(trust_env=False, timeout=60.0) as c:
        for label, path, tok in endpoints:
            r_id = c.get(f"http://127.0.0.1:8000{path}", headers={"Authorization": f"Bearer {tok}", "Accept-Encoding": "identity"})
            # Inspect raw HTTP wire length on gzip via stream raw socket or httpx raw headers
            r_gz = c.get(f"http://127.0.0.1:8000{path}", headers={"Authorization": f"Bearer {tok}", "Accept-Encoding": "gzip"})
            item_count = len(r_id.json()) if isinstance(r_id.json(), list) else None
            # For gzip wire size, Content-Length header gives exact compressed bytes when set
            wire_gz = int(r_gz.headers.get("content-length") or len(r_gz.content))
            out[label] = {
                "status": r_id.status_code,
                "items_returned": item_count,
                "identity_bytes": len(r_id.content),
                "gzip_request_wire_bytes": wire_gz,
                "gzip_content_encoding": r_gz.headers.get("content-encoding"),
            }
    return out


def run_c1_baselines(out_dir: Path, dsn: str, before_sha: str, after_sha: str, by_email: dict[str, Any]) -> dict[str, Any]:
    u1 = by_email["eval-001@example.com"]
    u_100 = by_email["eval-028@example.com"]
    u_1000 = by_email["eval-029@example.com"]

    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        cur.execute("SELECT id::text FROM public.meetings WHERE user_id = %s AND status = 'completed' ORDER BY created_at DESC LIMIT 1", (u1["id"],))
        mid_u1 = cur.fetchone()[0]

    rounds: list[dict[str, Any]] = []
    for rnd in range(1, 4):
        for ver, sha in [("before", before_sha), ("after", after_sha)]:
            tok_u1 = _mint_user_token(u1["id"])
            tok_100 = _mint_user_token(u_100["id"])
            tok_1000 = _mint_user_token(u_1000["id"])
            state = _switch_and_warm(sha=sha, label=ver, compose_override=COMPOSE_FIXPASS, tok_warmup=tok_u1)
            payloads = _measure_payload_bytes(tok_u1, mid_u1, tok_100, tok_1000)

            # Adaptive sample cap for 1000-row endpoint matches Phase 2 A-11
            with httpx.Client(trust_env=False, timeout=60.0) as c:
                probe_ms = []
                for _ in range(3):
                    t0 = time.perf_counter()
                    c.get("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok_1000}", "Accept-Encoding": "identity"})
                    probe_ms.append((time.perf_counter() - t0) * 1000.0)
            med_1000 = sorted(probe_ms)[1]
            n_1000, w_1000 = (100, 10) if med_1000 < 300.0 else ((60, 10) if med_1000 < 1000.0 else (15, 3))

            specs = [
                ("users_me", "GET /users/me", "/users/me", [tok_u1], 10, 100),
                ("meetings_40", "GET /meetings (40 rows)", "/meetings", [tok_u1], 10, 100),
                ("meetings_100", "GET /meetings (100 rows)", "/meetings", [tok_100], 10, 60),
                ("meetings_1000", "GET /meetings (1000 rows)", "/meetings", [tok_1000], w_1000, n_1000),
                ("meeting_detail", "GET /meetings/{id}", f"/meetings/{mid_u1}", [tok_u1], 10, 100),
            ]
            ep_results: dict[str, Any] = {}
            for ep_key, ep_label, ep_path, ep_toks, w, n in specs:
                print(f"[C1] round={rnd} ver={ver} ep={ep_key} warmup={w} samples={n}", flush=True)
                res = _k6_baseline_run(
                    out_dir=out_dir,
                    tag=f"c1_r{rnd}_{ver}_{ep_key}",
                    path=ep_path,
                    endpoint_label=ep_label,
                    tokens_payload=ep_toks,
                    warmup=w,
                    samples=n,
                    extra_headers={"Accept-Encoding": "identity"},
                )
                ep_results[ep_key] = res

            rounds.append({
                "round": rnd,
                "version": ver,
                "runtime_state": state,
                "payload_bytes": payloads,
                "endpoints": ep_results,
            })
            save_json(out_dir / "c1_baselines_partial.json", {"rounds": rounds})

    doc = {"metric_id": "C1", "timestamp_utc": datetime.now(timezone.utc).isoformat(), "rounds": rounds}
    save_json(out_dir / "c1_baselines.json", doc)
    return doc


def _first_503_from_csv(csv_path: Path, t_measure_start_epoch: float) -> float | None:
    first_ts = None
    with csv_path.open("r", encoding="utf-8", errors="replace") as fh:
        for row in csv.DictReader(fh):
            if row.get("metric_name") != "http_req_duration":
                continue
            if (row.get("status") or "").strip() == "503":
                ts = float(row["timestamp"])
                if first_ts is None or ts < first_ts:
                    first_ts = ts
    if first_ts is None:
        return None
    return round(max(0.0, first_ts - t_measure_start_epoch), 3)


def run_c2_ladders(out_dir: Path, dsn: str, before_sha: str, after_sha: str, users: list[dict[str, Any]]) -> dict[str, Any]:
    load_users = [u for u in users if u["role"] == "load"]
    providers: list[dict[str, Any]] = []
    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        for u in load_users:
            cur.execute("SELECT id::text FROM public.meetings WHERE user_id = %s AND status = 'completed' ORDER BY created_at DESC LIMIT 1", (u["id"],))
            providers.append({
                "id": u["id"],
                "email": u["email"],
                "meeting_id": cur.fetchone()[0],
                "prov": EvalTokenProvider(user_id=u["id"], refresh_leeway_seconds=300),
            })

    def _fresh_tokens() -> list[dict[str, Any]]:
        out = []
        for p in providers:
            for att in range(8):
                try:
                    t = p["prov"].get_token()
                    break
                except Exception as exc:
                    if "429" in str(exc) and att < 7:
                        time.sleep(min(60, 15 * (att + 1)))
                        continue
                    raise
            out.append({"id": p["id"], "email": p["email"], "token": t, "meeting_id": p["meeting_id"]})
            time.sleep(0.15)
        return out

    ladders_spec = [
        ("mix", "mix", [2, 5, 10, 20, 40]),
        ("users_me", "users_me", [20, 40, 80, 120]),
    ]

    partial_path = out_dir / "c2_ladders_partial.json"
    runs: list[dict[str, Any]] = []
    if partial_path.exists():
        loaded = json.loads(partial_path.read_text(encoding="utf-8")).get("runs", [])
        runs = [
            r for r in loaded
            if r.get("runtime_state", {}).get("sha") == (before_sha if r.get("version") == "before" else after_sha)
        ]
    done_keys = {(r["round"], r["version"], r["ladder"]) for r in runs}

    for rnd in range(1, 4):
        for ver, sha in [("before", before_sha), ("after", after_sha)]:
            if all((rnd, ver, ln) in done_keys for ln, _, _ in ladders_spec):
                continue
            toks = _fresh_tokens()
            for ladder_name, k6_mode, rates in ladders_spec:
                if (rnd, ver, ladder_name) in done_keys:
                    continue
                state = _switch_and_warm(sha=sha, label=ver, compose_override=COMPOSE_FIXPASS, tok_warmup=toks[0]["token"])
                tmp_tok = out_dir / "raw" / f"_tmp_c2_r{rnd}_{ver}_{ladder_name}_tokens.json"
                tmp_tok.write_text(json.dumps(toks), encoding="utf-8")
                steps_out: list[dict[str, Any]] = []

                try:
                    for idx, rate in enumerate(rates):
                        tag = f"c2_r{rnd}_{ver}_{ladder_name}_r{rate}"
                        print(f"[C2] {tag} starting (5s warmup + 25s measure)", flush=True)
                        csv_path = out_dir / "raw" / f"{tag}.csv"
                        sum_path = out_dir / "raw" / f"{tag}_k6_summary.json"
                        pre_vus = min(300, max(20, rate * 2))
                        max_vus = min(600, max(120, rate * 5))

                        env = os.environ.copy()
                        env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
                        env["K6_NO_USAGE_REPORT"] = "true"
                        env["EVAL_BASE_URL"] = "http://127.0.0.1:8000"
                        env["EVAL_RATE"] = str(rate)
                        env["EVAL_WARMUP_DURATION"] = "5s"
                        env["EVAL_DURATION"] = "25s"
                        env["EVAL_PREALLOCATED_VUS"] = str(pre_vus)
                        env["EVAL_MAX_VUS"] = str(max_vus)
                        env["EVAL_STEP_LABEL"] = tag
                        env["EVAL_MODE"] = k6_mode
                        env["EVAL_TIMEOUT"] = "15s"
                        env["EVAL_TOKENS_FILE"] = str(tmp_tok.resolve())

                        collector = TelemetryCollector(
                            out_path=out_dir / "raw" / f"{tag}_telemetry.jsonl",
                            base_url="http://127.0.0.1:8000",
                            interval_seconds=1.0,
                            step_label=tag,
                        )
                        collector.start()
                        t_step_start = time.time()
                        try:
                            proc = subprocess.run(
                                [K6_BIN, "run", "--quiet", "--out", f"csv={csv_path}", "--summary-export", str(sum_path), str(K6_STEP_JS)],
                                cwd=EVAL_ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=1800,
                            )
                        finally:
                            collector.stop()

                        parsed = parse_k6_csv(csv_path, phase_filter="measure")
                        k6_sum = json.loads(sum_path.read_text(encoding="utf-8")) if sum_path.exists() else {}
                        sum_drops = int((k6_sum.get("metrics", {}).get("dropped_iterations") or {}).get("values", {}).get("count", 0))
                        drops = max(int(parsed.get("dropped_iterations") or 0), sum_drops)
                        tel = summarize_telemetry(out_dir / "raw" / f"{tag}_telemetry.jsonl").get(tag, {})
                        host_cpu_max = tel.get("host_cpu_max_pct")
                        k6_cpu_max = tel.get("k6_cpu_host_max_pct")
                        sc = parsed["status_counts"]
                        has_overload = (sc.get("503", 0) > 0) or (sc.get("0", 0) > 0) or ((parsed["latency_ms"].get("p95") or 0) > 5000)
                        over_70 = (host_cpu_max is not None and host_cpu_max > 70.0) or (k6_cpu_max is not None and k6_cpu_max > 70.0)

                        if drops > 0 and not has_overload:
                            validity = "INVALID (k6 generator dropped_iterations > 0)"
                        elif over_70 and not has_overload:
                            validity = "INVALID (host/k6 CPU > 70%)"
                        elif drops > 0 and has_overload:
                            validity = "OVERLOAD (hang/overload-induced drops)"
                        else:
                            validity = "VALID"

                        steps_out.append({
                            "target_rps": rate,
                            "k6_exit_code": proc.returncode,
                            "achieved_rps": parsed["achieved_rps"],
                            "requests_total": parsed["requests_total"],
                            "error_rate_pct": parsed["error_rate_pct"],
                            "status_counts": sc,
                            "latency_ms": parsed["latency_ms"],
                            "dropped_iterations": drops,
                            "first_503_s": _first_503_from_csv(csv_path, t_step_start + 15.0),
                            "validity": validity,
                            "telemetry": tel,
                        })

                        if idx < len(rates) - 1:
                            time.sleep(15.0 if has_overload else 8.0)
                finally:
                    if tmp_tok.exists():
                        tmp_tok.unlink()

                runs.append({
                    "round": rnd,
                    "version": ver,
                    "ladder": ladder_name,
                    "runtime_state": state,
                    "steps": steps_out,
                })
                save_json(out_dir / "c2_ladders_partial.json", {"runs": runs})

    doc = {"metric_id": "C2", "timestamp_utc": datetime.now(timezone.utc).isoformat(), "runs": runs}
    save_json(out_dir / "c2_ladders.json", doc)
    return doc


def run_c3_overload_recovery(out_dir: Path, dsn: str, before_sha: str, after_sha: str, users: list[dict[str, Any]]) -> dict[str, Any]:
    """users_me @ 100 rps for 30s, then poll /health and /users/me up to 300s (3 rotated rounds)."""
    load_users = [u for u in users if u["role"] == "load"]
    runs: list[dict[str, Any]] = []

    for rnd in range(1, 4):
        toks = [{"id": u["id"], "email": u["email"], "token": _mint_user_token(u["id"])} for u in load_users]
        for ver, sha in [("before", before_sha), ("after", after_sha)]:
            tag = f"c3_r{rnd}_{ver}"
            print(f"[C3] {tag} switching & running 100 rps overload + recovery", flush=True)
            state = _switch_and_warm(sha=sha, label=ver, compose_override=COMPOSE_FIXPASS, tok_warmup=toks[0]["token"])
            csv_path = out_dir / "raw" / f"{tag}.csv"
            sum_path = out_dir / "raw" / f"{tag}_k6_summary.json"
            tmp_tok = out_dir / "raw" / f"_tmp_{tag}_tokens.json"
            tmp_tok.write_text(json.dumps(toks), encoding="utf-8")

            env = os.environ.copy()
            env["NO_PROXY"] = env["no_proxy"] = "127.0.0.1,localhost,::1"
            env["K6_NO_USAGE_REPORT"] = "true"
            env["EVAL_BASE_URL"] = "http://127.0.0.1:8000"
            env["EVAL_RATE"] = "100"
            env["EVAL_WARMUP_DURATION"] = "0s"
            env["EVAL_DURATION"] = "30s"
            env["EVAL_PREALLOCATED_VUS"] = "200"
            env["EVAL_MAX_VUS"] = "500"
            env["EVAL_STEP_LABEL"] = tag
            env["EVAL_MODE"] = "users_me"
            env["EVAL_TIMEOUT"] = "15s"
            env["EVAL_TOKENS_FILE"] = str(tmp_tok.resolve())

            stop_ev = threading.Event()
            load_active = {"active": True}
            health_samples: list[dict[str, Any]] = []
            userme_samples: list[dict[str, Any]] = []
            pool_samples: list[dict[str, Any]] = []
            t0_pc = time.perf_counter()
            u1_tok = toks[0]["token"]

            def _ph():
                with httpx.Client(trust_env=False, timeout=2.0) as c:
                    while not stop_ev.is_set():
                        s0 = time.perf_counter()
                        st = 0
                        try:
                            st = c.get("http://127.0.0.1:8000/health").status_code
                        except Exception:
                            pass
                        health_samples.append({"t_s": round(s0 - t0_pc, 2), "phase": "overload" if load_active["active"] else "recovery", "status": st, "lat_ms": round((time.perf_counter() - s0) * 1000.0, 2)})
                        stop_ev.wait(max(0.05, 1.0 - (time.perf_counter() - s0)))

            def _pu():
                with httpx.Client(trust_env=False, timeout=5.0) as c:
                    while not stop_ev.is_set():
                        s0 = time.perf_counter()
                        st = 0
                        try:
                            st = c.get("http://127.0.0.1:8000/users/me", headers={"Authorization": f"Bearer {u1_tok}"}).status_code
                        except Exception:
                            pass
                        userme_samples.append({"t_s": round(s0 - t0_pc, 2), "phase": "overload" if load_active["active"] else "recovery", "status": st, "lat_ms": round((time.perf_counter() - s0) * 1000.0, 2)})
                        stop_ev.wait(max(0.1, 5.0 - (time.perf_counter() - s0)))

            def _pp():
                with httpx.Client(trust_env=False, timeout=2.0) as c:
                    while not stop_ev.is_set():
                        s0 = time.perf_counter()
                        pl = None
                        try:
                            r = c.get("http://127.0.0.1:8000/debug/db-pool")
                            if r.status_code == 200:
                                pl = r.json()
                        except Exception:
                            pass
                        pool_samples.append({"t_s": round(s0 - t0_pc, 2), "pool": pl})
                        stop_ev.wait(max(0.1, 1.0 - (time.perf_counter() - s0)))

            threads = [threading.Thread(target=fn, daemon=True) for fn in (_ph, _pu, _pp)]
            for th in threads:
                th.start()

            load_epoch = time.time()
            try:
                proc = subprocess.run(
                    [K6_BIN, "run", "--quiet", "--out", f"csv={csv_path}", "--summary-export", str(sum_path), str(K6_STEP_JS)],
                    cwd=EVAL_ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=90,
                )
            finally:
                if tmp_tok.exists():
                    tmp_tok.unlink()

            load_active["active"] = False
            load_end_t = round(time.perf_counter() - t0_pc, 2)

            health_rec_t = None
            userme_rec_t = None
            rec_deadline = time.monotonic() + 300.0
            while time.monotonic() < rec_deadline:
                rh = [x for x in health_samples if x["phase"] == "recovery"]
                if health_rec_t is None and len(rh) >= 5:
                    for idx in range(len(rh) - 4):
                        win = rh[idx:idx + 5]
                        if all(w["status"] == 200 and w["lat_ms"] <= 1000.0 for w in win):
                            health_rec_t = round(win[-1]["t_s"] - load_end_t, 2)
                            break
                ru = [x for x in userme_samples if x["phase"] == "recovery"]
                if userme_rec_t is None and len(ru) >= 3:
                    for idx in range(len(ru) - 2):
                        win = ru[idx:idx + 3]
                        if all(w["status"] == 200 and w["lat_ms"] <= 250.0 for w in win):
                            userme_rec_t = round(win[-1]["t_s"] - load_end_t, 2)
                            break
                if health_rec_t is not None and userme_rec_t is not None:
                    time.sleep(5.0)
                    break
                time.sleep(1.0)

            stop_ev.set()
            for th in threads:
                th.join(timeout=3.0)

            parsed = parse_k6_csv(csv_path, phase_filter="measure")
            sc = parsed["status_counts"]
            total_req = max(1, parsed["requests_total"])
            during_h = [x for x in health_samples if x["phase"] == "overload"]
            runs.append({
                "round": rnd,
                "version": ver,
                "tag": tag,
                "runtime_state": state,
                "k6_exit_code": proc.returncode,
                "status_counts": sc,
                "requests_total": parsed["requests_total"],
                "fast_503_pct": round(100.0 * sc.get("503", 0) / total_req, 2),
                "client_timeout_pct": round(100.0 * sc.get("0", 0) / total_req, 2),
                "ok_200_pct": round(100.0 * sc.get("200", 0) / total_req, 2),
                "first_503_s": _first_503_from_csv(csv_path, load_epoch),
                "latency_ms": parsed["latency_ms"],
                "health_during_200_of_total": f"{sum(1 for x in during_h if x['status'] == 200)}/{len(during_h)}",
                "health_during_max_ms": max((x["lat_ms"] for x in during_h), default=None),
                "health_recovery_s": health_rec_t,
                "userme_recovery_s": userme_rec_t,
                "pool_in_use_max": max((x["pool"]["connections_in_use"] for x in pool_samples if x.get("pool")), default=None),
                "pool_waiting_max": max((x["pool"]["waiting"] for x in pool_samples if x.get("pool")), default=None),
            })
            save_json(out_dir / "c3_overload_partial.json", {"runs": runs})

    doc = {"metric_id": "C3", "timestamp_utc": datetime.now(timezone.utc).isoformat(), "runs": runs}
    save_json(out_dir / "c3_overload.json", doc)
    return doc


def run_c4_slow_db(out_dir: Path, dsn: str, before_sha: str, after_sha: str, by_email: dict[str, Any]) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(dsn)
    target_host = parsed.hostname or ""
    target_port = parsed.port or 5432
    creds, _ = parsed.netloc.rsplit("@", 1)
    proxied_url = urllib.parse.urlunparse(parsed._replace(netloc=f"{creds}@host.docker.internal:13004"))

    u1 = by_email["eval-001@example.com"]
    tok1 = _mint_user_token(u1["id"])

    proxy_proc = subprocess.Popen(
        [
            sys.executable, str(EVAL_ROOT / "eval/harness/fault/delay_proxy.py"),
            "--listen-port", "13004", "--control-port", "13005",
            "--target-host", target_host, "--target-port", str(target_port), "--delay-ms", "0",
        ],
        cwd=SUT_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(1.0)
    results: list[dict[str, Any]] = []
    try:
        for ver, sha in [("before", before_sha), ("after", after_sha)]:
            with httpx.Client(trust_env=False, timeout=10.0) as c:
                c.post("http://127.0.0.1:13005/stub-config", json={"delay_ms": 0.0, "reset": True})
            state = _switch_and_warm(
                sha=sha, label=ver, compose_override=COMPOSE_DBDELAY,
                tok_warmup=tok1, extra_env={"EVAL_PROXIED_DATABASE_URL": proxied_url},
            )
            tiers: dict[str, Any] = {}
            for delay_ms in (200.0, 1000.0):
                with httpx.Client(trust_env=False, timeout=10.0) as c:
                    c.post("http://127.0.0.1:13005/stub-config", json={"delay_ms": delay_ms, "reset": True})
                    time.sleep(0.3)

                req_samples: list[dict[str, Any]] = []
                lock = threading.Lock()

                def _fire(ep_path: str):
                    s0 = time.perf_counter()
                    st = 0
                    try:
                        with httpx.Client(trust_env=False, timeout=15.0) as hc:
                            st = hc.get(f"http://127.0.0.1:8000{ep_path}", headers={"Authorization": f"Bearer {tok1}"}).status_code
                    except Exception:
                        pass
                    dt_ms = round((time.perf_counter() - s0) * 1000.0, 2)
                    with lock:
                        req_samples.append({"path": ep_path, "status": st, "lat_ms": dt_ms})

                # Open-loop 10 rps for 20s alternating GET /meetings and GET /users/me (200 reqs)
                workers: list[threading.Thread] = []
                t_start = time.perf_counter()
                for i in range(200):
                    ep = "/meetings" if i % 2 == 0 else "/users/me"
                    th = threading.Thread(target=_fire, args=(ep,), daemon=True)
                    th.start()
                    workers.append(th)
                    target_t = (i + 1) * 0.1
                    sl = target_t - (time.perf_counter() - t_start)
                    if sl > 0:
                        time.sleep(sl)
                for th in workers:
                    th.join(timeout=18.0)

                sc: dict[str, int] = {}
                for s in req_samples:
                    sc[str(s["status"])] = sc.get(str(s["status"]), 0) + 1
                total = max(1, len(req_samples))
                lats = sorted(s["lat_ms"] for s in req_samples)
                tiers[f"delay_{int(delay_ms)}ms"] = {
                    "delay_ms": delay_ms,
                    "requests_total": len(req_samples),
                    "status_counts": sc,
                    "fast_503_pct": round(100.0 * sc.get("503", 0) / total, 2),
                    "timeout_0_pct": round(100.0 * sc.get("0", 0) / total, 2),
                    "ok_200_pct": round(100.0 * sc.get("200", 0) / total, 2),
                    "unhandled_500_count": sc.get("500", 0),
                    "p50_ms": lats[int(len(lats) * 0.50)],
                    "p95_ms": lats[int(len(lats) * 0.95)],
                }
            results.append({"version": ver, "runtime_state": state, "tiers": tiers})
    finally:
        proxy_proc.terminate()
        proxy_proc.wait(timeout=5)
        _switch_and_warm(sha=after_sha, label="after", compose_override=COMPOSE_FIXPASS, tok_warmup=tok1)

    doc = {"metric_id": "C4", "timestamp_utc": datetime.now(timezone.utc).isoformat(), "results": results}
    save_json(out_dir / "c4_slow_db.json", doc)
    return doc


def _redis_arq_snapshot() -> dict[str, Any]:
    keys_res = subprocess.run(
        ["docker", "compose", "exec", "-T", "redis", "redis-cli", "KEYS", "arq:*"],
        cwd=SUT_DIR, capture_output=True, text=True, timeout=10,
    )
    keys = sorted([k.strip() for k in keys_res.stdout.splitlines() if k.strip()])
    detail: dict[str, Any] = {}
    for k in keys:
        t_res = subprocess.run(["docker", "compose", "exec", "-T", "redis", "redis-cli", "TYPE", k], cwd=SUT_DIR, capture_output=True, text=True, timeout=10)
        tp = t_res.stdout.strip()
        ttl_res = subprocess.run(["docker", "compose", "exec", "-T", "redis", "redis-cli", "TTL", k], cwd=SUT_DIR, capture_output=True, text=True, timeout=10)
        val_info: Any = None
        if tp == "list":
            l_res = subprocess.run(["docker", "compose", "exec", "-T", "redis", "redis-cli", "LLEN", k], cwd=SUT_DIR, capture_output=True, text=True, timeout=10)
            val_info = {"llen": int(l_res.stdout.strip() or 0)}
        elif tp == "zset":
            z_res = subprocess.run(["docker", "compose", "exec", "-T", "redis", "redis-cli", "ZCARD", k], cwd=SUT_DIR, capture_output=True, text=True, timeout=10)
            val_info = {"zcard": int(z_res.stdout.strip() or 0)}
        detail[k] = {"type": tp, "ttl_s": int(ttl_res.stdout.strip() or -999), "info": val_info}
    return detail


def run_c5_reverify(out_dir: Path, dsn: str, after_sha: str, by_email: dict[str, Any]) -> dict[str, Any]:
    u1 = by_email["eval-001@example.com"]
    u2 = by_email["eval-002@example.com"]
    tok1 = _mint_user_token(u1["id"])

    # 1. R-16 NUL fuzz across every non-AI route + NUL validation check on AI/ask routes (expected 422 before AI)
    _switch_and_warm(sha=after_sha, label="after", compose_override=COMPOSE_FIXPASS, tok_warmup=tok1)
    temp_conv_id = str(uuid.uuid4())
    with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO public.ask_ai_conversations (id, user_id, title, last_message_at, created_at) VALUES (%s, %s, 'EVAL_C5_R16', now(), now())", (temp_conv_id, u1["id"]))
        conn.commit()

    nul_probes: list[dict[str, Any]] = []
    try:
        with httpx.Client(trust_env=False, timeout=20.0) as c:
            spec = c.get("http://127.0.0.1:8000/openapi.json").json()
            dummy_uuid = str(uuid.uuid4())
            auth_h = {"Authorization": f"Bearer {tok1}", "Content-Type": "application/json"}
            for path_tmpl, ops in spec.get("paths", {}).items():
                if path_tmpl.startswith("/debug/") or path_tmpl == "/health":
                    continue
                target_path = (
                    path_tmpl
                    .replace("{meeting_id}", dummy_uuid)
                    .replace("{conversation_id}", temp_conv_id if "ask" in path_tmpl else dummy_uuid)
                    .replace("{event_id}", "eval_evt_1")
                )
                for method in ops:
                    ml = method.upper()
                    if ml in ("POST", "PATCH"):
                        body = {
                            "title": "hello\x00world",
                            "question": "hello\x00world",
                            "meeting_url": "https://meet.google.com/abc\x00",
                            "bot_display_name": "Bot\x00",
                            "ask_ai_instructions": "Instr\x00",
                            "plan": "pro\x00",
                            "razorpay_order_id": "ord\x00",
                            "razorpay_payment_id": "pay\x00",
                            "razorpay_signature": "sig\x00",
                            "user_id": u1["id"],
                            "meeting_id": dummy_uuid,
                            "status": "failed",
                            "error_message": "err\x00",
                        }
                        r = c.request(ml, f"http://127.0.0.1:8000{target_path}", headers=auth_h, json=body)
                        nul_probes.append({"route": f"{ml} {path_tmpl}", "status": r.status_code})
    finally:
        with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM public.ask_ai_conversations WHERE id = %s", (temp_conv_id,))
            conn.commit()

    r16_5xx = [p for p in nul_probes if p["status"] >= 500]
    r16_res = {
        "total_nul_probes": len(nul_probes),
        "statuses": {k: sum(1 for x in nul_probes if x["status"] == k) for k in sorted(set(x["status"] for x in nul_probes))},
        "server_5xx_count": len(r16_5xx),
        "probes": nul_probes,
        "passed": len(r16_5xx) == 0,
    }

    # 2. R-01 Status Machine Matrix on local throwaway Postgres (using phase3_step1_local.run_r01_status_machine)
    r01_proc = subprocess.run(
        [
            str(SUT_DIR / "backend/venv/Scripts/python.exe"),
            str(EVAL_ROOT / "eval/harness/phase3_step1_local.py"),
            "--out-dir", str(out_dir / "raw" / "r01_after"),
            "--backend-dir", str(SUT_DIR / "backend"),
        ],
        cwd=SUT_DIR, capture_output=True, text=True, timeout=240,
    )
    if r01_proc.returncode != 0:
        raise RuntimeError(f"phase3_step1_local failed ({r01_proc.returncode}): {r01_proc.stdout}\n{r01_proc.stderr}")
    r01_json = json.loads((out_dir / "raw" / "r01_after" / "step1_local_r01_r02_r08.json").read_text(encoding="utf-8"))["r01_status_machine"]

    # 3. R-20 Redis outage with 5-minute (300s) post-recovery wait + arq queue inspection
    rec_stub = subprocess.Popen(
        [sys.executable, str(EVAL_ROOT / "eval/harness/fault/recorder_stub.py"), "--port", "13000", "--max-capacity", "1", "--session-seconds", "15.0"],
        cwd=SUT_DIR, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    time.sleep(0.8)
    r20_created: list[str] = []
    try:
        subprocess.run(["docker", "compose", "exec", "-T", "redis", "redis-cli", "FLUSHALL"], cwd=SUT_DIR, capture_output=True, timeout=10)
        _switch_and_warm(sha=after_sha, label="after", compose_override=COMPOSE_DISPATCH, tok_warmup=tok1)
        time.sleep(3.0)

        with httpx.Client(trust_env=False, timeout=15.0) as c:
            r1 = c.post("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok1}"}, json={"meeting_url": "https://meet.google.com/c5-r20-1"})
            if r1.status_code == 200:
                r20_created.append(r1.json()["id"])
            time.sleep(3.0)
            r2 = c.post("http://127.0.0.1:8000/meetings", headers={"Authorization": f"Bearer {tok1}"}, json={"meeting_url": "https://meet.google.com/c5-r20-2"})
            q_mid = r2.json().get("id") if r2.status_code == 200 else None
            if q_mid:
                r20_created.append(q_mid)

        time.sleep(1.5)
        arq_before_stop = _redis_arq_snapshot()
        subprocess.run(["docker", "compose", "stop", "redis"], cwd=SUT_DIR, check=True, capture_output=True, timeout=30)
        time.sleep(60.0)
        subprocess.run(["docker", "compose", "start", "redis"], cwd=SUT_DIR, check=True, capture_output=True, timeout=30)

        t_rec0 = time.perf_counter()
        dispatched_at_s = None
        final_q_st = "unknown"
        arq_timeline: list[dict[str, Any]] = []
        deadline = time.monotonic() + 300.0
        while time.monotonic() < deadline:
            elapsed = round(time.perf_counter() - t_rec0, 1)
            with psycopg.connect(dsn, connect_timeout=10) as conn, conn.cursor() as cur:
                cur.execute("SELECT status FROM public.meetings WHERE id = %s", (q_mid,))
                final_q_st = cur.fetchone()[0]
            arq_snap = _redis_arq_snapshot()
            arq_timeline.append({"t_s": elapsed, "meeting_status": final_q_st, "arq_keys": arq_snap})
            if final_q_st != "queued":
                dispatched_at_s = elapsed
                break
            time.sleep(10.0)

        r20_res = {
            "queued_meeting_id": q_mid,
            "arq_before_redis_stop": arq_before_stop,
            "dispatched_after_restart": dispatched_at_s is not None,
            "dispatched_at_seconds": dispatched_at_s,
            "final_status": final_q_st,
            "arq_poll_samples": len(arq_timeline),
            "arq_first_after_restart": arq_timeline[0] if arq_timeline else None,
            "arq_last": arq_timeline[-1] if arq_timeline else None,
        }
    finally:
        subprocess.run(["docker", "compose", "start", "redis"], cwd=SUT_DIR, capture_output=True, timeout=30)
        if r20_created:
            with psycopg.connect(dsn, connect_timeout=15) as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM public.meetings WHERE id::text = ANY(%s)", (r20_created,))
                conn.commit()
        subprocess.run(["docker", "compose", "exec", "-T", "redis", "redis-cli", "FLUSHALL"], cwd=SUT_DIR, capture_output=True, timeout=10)
        rec_stub.terminate()
        rec_stub.wait(timeout=5)
        _switch_and_warm(sha=after_sha, label="after", compose_override=COMPOSE_FIXPASS, tok_warmup=tok1)

    doc = {
        "metric_id": "C5",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "r16_nul_fuzz": r16_res,
        "r01_postgres_matrix": {
            "exit_code": r01_proc.returncode,
            "total_pairs": r01_json["total_pairs"],
            "matches": r01_json["matches"],
            "mismatch_count": r01_json["mismatch_count"],
            "mismatches": r01_json["mismatches"],
        },
        "r20_5min_watch": r20_res,
    }
    save_json(out_dir / "c5_reverify.json", doc)
    return doc


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Part C rotated BEFORE/AFTER measurements and C5 checks.")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--step", choices=["c1", "c2", "c3", "c4", "c5", "all"], default="all")
    args = parser.parse_args()
    out_dir = Path(args.out_dir)

    before_sha = _git_sha("origin/main")
    after_sha = _git_sha("fix/perf-reliability")
    dsn = get_postgres_dsn()
    users = json.loads(EVAL_USERS_PATH.read_text(encoding="utf-8"))["users"]
    by_email = {u["email"]: u for u in users}

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        pre_s1 = snapshot_protected_users(conn)
        act = check_no_active_meetings(conn)
        if not act["ok"]:
            raise RuntimeError(f"S5 ABORT: active meetings before Part C: {act}")
        ai_before = count_ai_usage_events(conn)

    try:
        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
            except Exception:
                pass
        if args.step in ("c1", "all"):
            run_c1_baselines(out_dir, dsn, before_sha, after_sha, by_email)
        if args.step in ("c2", "all"):
            run_c2_ladders(out_dir, dsn, before_sha, after_sha, users)
        if args.step in ("c3", "all"):
            run_c3_overload_recovery(out_dir, dsn, before_sha, after_sha, users)
        if args.step in ("c4", "all"):
            run_c4_slow_db(out_dir, dsn, before_sha, after_sha, by_email)
        if args.step in ("c5", "all"):
            run_c5_reverify(out_dir, dsn, after_sha, by_email)
    finally:
        # Always return SUT_DIR to fix/perf-reliability cleanly
        subprocess.run(["git", "checkout", "fix/perf-reliability"], cwd=SUT_DIR, capture_output=True, text=True)

    with psycopg.connect(dsn, connect_timeout=15) as conn:
        post_s1 = snapshot_protected_users(conn)
        s1_cmp = compare_protected_snapshots(pre_s1, post_s1)
        ai_after = count_ai_usage_events(conn)

    ai_delta = int(ai_after["total_rows"]) - int(ai_before["total_rows"])
    if ai_delta != 0:
        raise RuntimeError(f"SAFETY VIOLATION: Part C spent {ai_delta} AI calls (expected 0)!")
    if not s1_cmp["invariant_preserved"]:
        raise RuntimeError(f"SAFETY VIOLATION: S1 diff detected: {s1_cmp}")

    print(json.dumps({"status": "DONE", "step": args.step, "ai_delta": ai_delta, "s1_preserved": True}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
