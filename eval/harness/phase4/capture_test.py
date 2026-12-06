"""Phase 4 LITE-AUTO capture harness (C1, C2 concurrency, C3 forced stop).

Runs strictly against a throwaway container (eval/docker-compose.phase4.yml)
with zero auth files mounted, zero backend DB writes, zero external AI calls,
and a local HTTP <audio> playback test page.
"""
from __future__ import annotations

import argparse
import functools
import http.server
import json
import os
import shutil
import socketserver
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EVAL_ROOT = Path(__file__).resolve().parents[2]
AUDIO_GEN_DIR = EVAL_ROOT / "data" / "audio_generated"
AUDIO_CAP_DIR = EVAL_ROOT / "data" / "audio_captured"
COMPOSE_PHASE4 = EVAL_ROOT / "docker-compose.phase4.yml"
CONTAINER_NAME = "meetiq-phase4-capture"
SUT_DIR = Path(r"E:\meeting-recorder-bot")


class _ReuseTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _make_handler(audio_dir: Path):
    class _AudioTestHandler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return  # quiet HTTP logs

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path == "/play":
                qs = urllib.parse.parse_qs(parsed.query)
                fname = qs.get("file", [""])[0]
                if not fname or "/" in fname or "\\" in fname or ".." in fname:
                    self.send_error(400, "Bad file")
                    return
                html = f"""<!doctype html>
<html>
<head><meta charset="utf-8"><title>MeetIQ Phase 4 Audio Test</title></head>
<body>
<audio id="player" src="/audio/{urllib.parse.quote(fname)}" preload="auto"></audio>
<script>
  const p = document.getElementById('player');
  window.__audioReady = false;
  window.__audioDuration = null;
  window.__playbackEnded = false;
  function markReady() {{
    if (isFinite(p.duration) && p.duration > 0) {{
      window.__audioDuration = p.duration;
      window.__audioReady = true;
    }}
  }}
  p.addEventListener('loadedmetadata', markReady);
  p.addEventListener('canplaythrough', markReady);
  p.addEventListener('ended', () => {{ window.__playbackEnded = true; }});
  window.startPlayback = () => p.play();
</script>
</body>
</html>"""
                body = html.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if parsed.path.startswith("/audio/"):
                fname = urllib.parse.unquote(parsed.path[len("/audio/"):])
                if "/" in fname or "\\" in fname or ".." in fname:
                    self.send_error(400, "Bad path")
                    return
                fpath = audio_dir / fname
                if not fpath.exists() or not fpath.is_file():
                    self.send_error(404, "Not found")
                    return
                size = fpath.stat().st_size
                range_hdr = self.headers.get("Range")
                start, end = 0, size - 1
                status = 200
                if range_hdr and range_hdr.startswith("bytes="):
                    spec = range_hdr[len("bytes="):].split(",")[0].strip()
                    p0, _, p1 = spec.partition("-")
                    if p0:
                        start = int(p0)
                        end = int(p1) if p1 else size - 1
                    elif p1:
                        start = max(0, size - int(p1))
                        end = size - 1
                    end = min(end, size - 1)
                    if start > end or start >= size:
                        self.send_error(416, "Range Not Satisfiable")
                        return
                    status = 206

                length = (end - start) + 1
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Accept-Ranges", "bytes")
                    if status == 206:
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                    self.send_header("Content-Length", str(length))
                    self.end_headers()
                    with fpath.open("rb") as fh:
                        fh.seek(start)
                        rem = length
                        while rem > 0:
                            chunk = fh.read(min(65536, rem))
                            if not chunk:
                                break
                            self.wfile.write(chunk)
                            rem -= len(chunk)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
                return

            self.send_error(404, "Unknown route")

    return _AudioTestHandler


class _DockerStatsSampler:
    """Samples `docker stats --no-stream` on the throwaway container every ~2s."""

    def __init__(self, container: str, out_path: Path, interval_s: float = 2.0) -> None:
        self.container = container
        self.out_path = out_path
        self.interval_s = interval_s
        self._stop = threading.Event()
        self._step = "init"
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.samples: list[dict[str, Any]] = []

    def set_step(self, step: str) -> None:
        with self._lock:
            self._step = step

    @staticmethod
    def _parse_mem_mb(raw: str) -> float | None:
        first = (raw or "").split("/")[0].strip()
        num, unit = "", ""
        for ch in first:
            if ch.isdigit() or ch == ".":
                num += ch
            else:
                unit += ch
        if not num:
            return None
        val = float(num)
        u = unit.strip().lower()
        if u.startswith("g"):
            return round(val * 1024.0, 2)
        if u.startswith("m"):
            return round(val, 2)
        if u.startswith("k"):
            return round(val / 1024.0, 3)
        return round(val / (1024.0 * 1024.0), 4)

    @staticmethod
    def _parse_pct(raw: str) -> float | None:
        try:
            return round(float((raw or "").strip().rstrip("%")), 3)
        except ValueError:
            return None

    def _loop(self) -> None:
        prev_ts: float | None = None
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        mode = "a" if (self.out_path.exists() and self.out_path.stat().st_size > 0) else "w"
        with self.out_path.open(mode, encoding="utf-8") as fh:
            while not self._stop.is_set():
                t0 = time.monotonic()
                dt_actual = round(t0 - prev_ts, 3) if prev_ts is not None else None
                prev_ts = t0
                try:
                    proc = subprocess.run(
                        ["docker", "stats", "--no-stream", "--format", "{{json .}}", self.container],
                        capture_output=True, text=True, timeout=5,
                    )
                    if proc.returncode == 0 and proc.stdout.strip():
                        obj = json.loads(proc.stdout.strip().splitlines()[0])
                        with self._lock:
                            cur_step = self._step
                        rec = {
                            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                            "step": cur_step,
                            "dt_actual_s": dt_actual,
                            "cpu_pct": self._parse_pct(obj.get("CPUPerc", "")),
                            "mem_mb": self._parse_mem_mb(obj.get("MemUsage", "")),
                            "mem_pct": self._parse_pct(obj.get("MemPerc", "")),
                            "pids": int(obj["PIDs"]) if str(obj.get("PIDs", "")).isdigit() else None,
                        }
                        self.samples.append(rec)
                        fh.write(json.dumps(rec) + "\n")
                        fh.flush()
                except Exception:
                    pass
                elapsed = time.monotonic() - t0
                rem = self.interval_s - elapsed
                if rem > 0:
                    self._stop.wait(rem)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=6.0)


def _ffprobe_duration(path: Path) -> tuple[bool, float | None, str | None]:
    if not path.exists() or path.stat().st_size == 0:
        return False, None, "file missing or zero bytes"
    proc = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        return False, None, proc.stderr.strip() or f"ffprobe exit {proc.returncode}"
    try:
        doc = json.loads(proc.stdout)
        dur = float((doc.get("format") or {}).get("duration") or 0.0)
        return dur > 0.0, round(dur, 6), None if dur > 0.0 else "duration <= 0"
    except Exception as exc:
        return False, None, str(exc)


def _full_decode_ok(path: Path) -> tuple[bool, str]:
    proc = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
        capture_output=True, text=True,
    )
    err = proc.stderr.strip()
    return (proc.returncode == 0 and err == ""), err


def _verify_throwaway_container() -> dict[str, Any]:
    insp_raw = subprocess.check_output(["docker", "inspect", CONTAINER_NAME], text=True)
    insp = json.loads(insp_raw)[0]
    mounts = [
        {"type": m.get("Type"), "source": m.get("Source"), "destination": m.get("Destination"), "rw": m.get("RW")}
        for m in insp.get("Mounts", [])
    ]
    forbidden_tokens = ("auth.json", "zoom-auth.json", "/app/auth", "browser-profiles")
    for m in mounts:
        src = (m.get("source") or "").replace("\\", "/").lower()
        dst = (m.get("destination") or "").replace("\\", "/").lower()
        for tok in forbidden_tokens:
            if tok in src or tok in dst:
                raise RuntimeError(f"SAFETY VIOLATION: forbidden auth mount in throwaway container: {m}")
        if src.endswith("meeting-bot/recordings"):
            raise RuntimeError(f"SAFETY VIOLATION: touched existing live recordings volume: {m}")

    # List /app paths inside container (names only, never file contents)
    ls_proc = subprocess.run(["docker", "exec", CONTAINER_NAME, "ls", "-la", "/app"], capture_output=True, text=True, check=True)
    app_entries = ls_proc.stdout.splitlines()
    for line in app_entries:
        name = line.split()[-1] if line.split() else ""
        if name in ("auth.json", "zoom-auth.json", "auth"):
            raise RuntimeError(f"SAFETY VIOLATION: auth path exists in throwaway container /app: {name}")

    env_proc = subprocess.run(["docker", "exec", CONTAINER_NAME, "sh", "-c", "env | cut -d= -f1 | sort"], capture_output=True, text=True, check=True)
    env_keys = env_proc.stdout.splitlines()
    forbidden_envs = [k for k in env_keys if any(x in k for x in ("SUPABASE", "BEARER_TOKEN", "AUTH_STATE"))]
    if forbidden_envs:
        raise RuntimeError(f"SAFETY VIOLATION: auth/supabase env keys present in throwaway container: {forbidden_envs}")

    # Verify PulseAudio + Xvfb are up inside container
    pactl_proc = subprocess.run(["docker", "exec", CONTAINER_NAME, "pactl", "info"], capture_output=True, text=True, check=True)
    return {
        "container": CONTAINER_NAME,
        "image": insp.get("Config", {}).get("Image"),
        "image_id": insp.get("Image"),
        "shm_size_bytes": insp.get("HostConfig", {}).get("ShmSize"),
        "mounts": mounts,
        "env_key_names": env_keys,
        "auth_mount_verified_absent": True,
        "pulseaudio_server": next((l.strip() for l in pactl_proc.stdout.splitlines() if "Server Name:" in l), ""),
    }


def _run_container_spec(spec: dict[str, Any], timeout_s: int) -> dict[str, Any]:
    proc = subprocess.run(
        ["docker", "exec", CONTAINER_NAME, "node", "/opt/eval/container_runner.mjs", json.dumps(spec)],
        capture_output=True, text=True, timeout=timeout_s,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"container_runner failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    # Parse last JSON line printed by container_runner
    for line in reversed(proc.stdout.strip().splitlines()):
        if line.strip().startswith("{"):
            return json.loads(line)
    raise RuntimeError(f"No JSON output from container_runner:\n{proc.stdout}\n{proc.stderr}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Run Phase 4 LITE-AUTO capture tests (C1, C2, C3).")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--step", choices=["c1", "c2", "c3", "all"], default="all")
    args = parser.parse_args()

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    AUDIO_CAP_DIR.mkdir(parents=True, exist_ok=True)

    # Load reference durations
    src_info: dict[str, Any] = {}
    for sid in ("J", "S5", "S5_noisy"):
        tl = json.loads((AUDIO_GEN_DIR / f"{sid}.timeline.json").read_text(encoding="utf-8"))
        src_info[sid] = tl["total_duration_s"]

    # Clean stale recordings in eval/data/audio_captured/ if starting full or overwrite per session
    server = _ReuseTCPServer(("0.0.0.0", 0), _make_handler(AUDIO_GEN_DIR))
    port = server.server_address[1]
    srv_thread = threading.Thread(target=server.serve_forever, daemon=True)
    srv_thread.start()
    print(f"[phase4] Local HTTP WAV server listening on 0.0.0.0:{port}", flush=True)

    subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_PHASE4), "up", "-d", "--force-recreate"],
        cwd=EVAL_ROOT, check=True, capture_output=True, text=True,
    )
    time.sleep(3.5)

    sampler: _DockerStatsSampler | None = None
    try:
        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)
            except Exception:
                pass
        container_audit = _verify_throwaway_container()
        (out_dir / "container_audit.json").write_text(json.dumps(container_audit, indent=2) + "\n", encoding="utf-8")
        print(f"[phase4] Container audit verified (auth_mount_verified_absent=True, {container_audit['pulseaudio_server']})", flush=True)

        sampler = _DockerStatsSampler(CONTAINER_NAME, out_dir / f"docker_stats_{args.step}.jsonl", interval_s=2.0)
        sampler.start()

        # C1: Single capture of S5 + S5_noisy (1 run each)
        if args.step in ("c1", "all"):
            c1_runs = []
            for ds in ("S5", "S5_noisy"):
                sid = f"c1_{ds}_r1"
                sampler.set_step(sid)
                print(f"[C1] Starting single capture {sid} (source={src_info[ds]:.2f}s)", flush=True)
                res = _run_container_spec({
                    "sessions": [{
                        "sessionId": sid,
                        "url": f"http://host.docker.internal:{port}/play?file={ds}.wav",
                        "mode": "full",
                        "waitAfterEndSeconds": 2.0,
                    }]
                }, timeout_s=int(src_info[ds] + 120))
                rec_info = res["results"][0]
                cap_path = AUDIO_CAP_DIR / f"{sid}.m4a"
                ok_probe, cap_dur, probe_err = _ffprobe_duration(cap_path)
                ok_dec, dec_err = _full_decode_ok(cap_path) if ok_probe else (False, "skipped")
                c1_runs.append({
                    "dataset": ds,
                    "session_id": sid,
                    "captured_file": f"eval/data/audio_captured/{sid}.m4a",
                    "source_duration_s": src_info[ds],
                    "captured_duration_s": cap_dur,
                    "ffprobe_ok": ok_probe,
                    "ffprobe_err": probe_err,
                    "decode_ok": ok_dec,
                    "decode_err": dec_err,
                    "runner": rec_info,
                })
                (out_dir / "c1_captures.json").write_text(json.dumps({"metric_id": "C1", "runs": c1_runs}, indent=2) + "\n", encoding="utf-8")

        # C2: Concurrency with J (N=1..4, 3 reps each; stop adding N on first invalid or completeness out of tolerance)
        if args.step in ("c2", "all"):
            c2_path = out_dir / "c2_concurrency.json"
            c2_levels = []
            done_ns: set[int] = set()
            if c2_path.exists():
                prev_c2 = json.loads(c2_path.read_text(encoding="utf-8"))
                c2_levels = prev_c2.get("levels", [])
                done_ns = {int(lv["n_concurrent"]) for lv in c2_levels}
            stop_c2 = False
            first_fail_n = None
            j_src = float(src_info["J"])
            tol_s = max(0.02 * j_src, 2.0)

            for n in (1, 2, 3, 4):
                if stop_c2 or n in done_ns:
                    continue
                reps = []
                level_valid_and_window_ok = True
                for rep in (1, 2, 3):
                    step_lbl = f"c2_n{n}_rep{rep}"
                    sampler.set_step(step_lbl)
                    sessions = [
                        {
                            "sessionId": f"c2_n{n}_r{rep}_s{k}",
                            "url": f"http://host.docker.internal:{port}/play?file=J.wav",
                            "mode": "full",
                            "waitAfterEndSeconds": 2.0,
                        }
                        for k in range(1, n + 1)
                    ]
                    print(f"[C2] Running N={n} rep={rep}/3 (~98s)", flush=True)
                    res = _run_container_spec({"sessions": sessions}, timeout_s=int(j_src + 150))
                    cap_outcomes = []
                    for r_item in res["results"]:
                        sid = r_item["sessionId"]
                        cap_path = AUDIO_CAP_DIR / f"{sid}.m4a"
                        ok_probe, cap_dur, probe_err = _ffprobe_duration(cap_path)
                        ok_dec, dec_err = _full_decode_ok(cap_path) if ok_probe else (False, "skipped")
                        diff_s = round(cap_dur - j_src, 4) if cap_dur is not None else None
                        # Note: harness stops 2.0s after playback ended; evaluate strict source tol AND post-roll window tol
                        within_tol = bool(ok_probe and ok_dec and diff_s is not None and abs(diff_s) <= tol_s)
                        within_postroll_tol = bool(ok_probe and ok_dec and cap_dur is not None and abs(cap_dur - (j_src + 2.0)) <= tol_s)
                        if not (ok_probe and ok_dec and within_postroll_tol):
                            level_valid_and_window_ok = False
                        cap_outcomes.append({
                            "session_id": sid,
                            "captured_file": f"eval/data/audio_captured/{sid}.m4a",
                            "source_duration_s": j_src,
                            "captured_duration_s": cap_dur,
                            "diff_s": diff_s,
                            "within_tolerance": within_tol,
                            "within_postroll_window_tolerance": within_postroll_tol,
                            "ffprobe_ok": ok_probe,
                            "ffprobe_err": probe_err,
                            "decode_ok": ok_dec,
                            "decode_err": dec_err,
                            "runner": r_item,
                        })
                    reps.append({"rep": rep, "captures": cap_outcomes})
                c2_levels.append({
                    "n_concurrent": n,
                    "tolerance_s": round(tol_s, 4),
                    "level_passed": all(c["within_tolerance"] for rp in reps for c in rp["captures"]),
                    "level_valid_and_postroll_passed": level_valid_and_window_ok,
                    "repetitions": reps,
                })
                c2_levels.sort(key=lambda x: x["n_concurrent"])
                (out_dir / "c2_concurrency.json").write_text(json.dumps({
                    "metric_id": "C2",
                    "first_failing_n": first_fail_n,
                    "levels": c2_levels,
                }, indent=2) + "\n", encoding="utf-8")
                if not level_valid_and_window_ok:
                    first_fail_n = n
                    stop_c2 = True
                    print(f"[C2] Stopping concurrency sweep at N={n} due to invalid file or audio truncation/drift outside post-roll window", flush=True)

            first_fail_strict = next((lv["n_concurrent"] for lv in c2_levels if not lv["level_passed"]), None)
            first_fail_window = next((lv["n_concurrent"] for lv in c2_levels if not lv.get("level_valid_and_postroll_passed", True)), None)
            (out_dir / "c2_concurrency.json").write_text(json.dumps({
                "metric_id": "C2",
                "first_failing_n": first_fail_window,
                "first_failing_n_strict_vs_source": first_fail_strict,
                "stopped_reason": (
                    f"Invalid file or capture outside post-roll tolerance at N={first_fail_window}"
                    if first_fail_window
                    else "All levels up to N=4 valid and within post-roll capture window (strict diff vs source reflects +2s stop delay)"
                ),
                "levels": c2_levels,
            }, indent=2) + "\n", encoding="utf-8")

        # C3: Forced stop with J, 3 times each: (a) normal stop at 30s, (b) SIGKILL at 30s
        if args.step in ("c3", "all"):
            c3_cases = []
            for case_name, mode_val in [("normal_stop_30s", "stop_at_30"), ("sigkill_30s", "sigkill_at_30")]:
                runs = []
                for rep in (1, 2, 3):
                    sid = f"c3_{case_name}_r{rep}"
                    sampler.set_step(sid)
                    print(f"[C3] Running {sid}", flush=True)
                    res = _run_container_spec({
                        "sessions": [{
                            "sessionId": sid,
                            "url": f"http://host.docker.internal:{port}/play?file=J.wav",
                            "mode": mode_val,
                            "cutSeconds": 30.0,
                        }]
                    }, timeout_s=120)
                    r_item = res["results"][0]
                    cap_path = AUDIO_CAP_DIR / f"{sid}.m4a"
                    ok_probe, cap_dur, probe_err = _ffprobe_duration(cap_path)
                    ok_dec, dec_err = _full_decode_ok(cap_path) if ok_probe else (False, "skipped")
                    runs.append({
                        "rep": rep,
                        "session_id": sid,
                        "mode": mode_val,
                        "captured_file": f"eval/data/audio_captured/{sid}.m4a",
                        "size_bytes": cap_path.stat().st_size if cap_path.exists() else 0,
                        "ffprobe_ok": ok_probe,
                        "ffprobe_err": probe_err,
                        "captured_duration_s": cap_dur,
                        "decode_ok": ok_dec,
                        "decode_err": dec_err,
                        "valid": bool(ok_probe and ok_dec),
                        "runner": r_item,
                    })
                c3_cases.append({"case": case_name, "runs": runs})
            (out_dir / "c3_forced_stop.json").write_text(json.dumps({"metric_id": "C3", "cases": c3_cases}, indent=2) + "\n", encoding="utf-8")

    finally:
        if sampler:
            sampler.stop()
        subprocess.run(
            ["docker", "compose", "-f", str(COMPOSE_PHASE4), "down"],
            cwd=EVAL_ROOT, capture_output=True, text=True,
        )
        server.shutdown()

    print(json.dumps({"status": "DONE", "step": args.step, "out_dir": str(out_dir)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
