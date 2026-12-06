"""Offline TTS + FFmpeg audio generator for Phase 4 / Phase 5 datasets.

Generates 16 kHz mono WAVs for J, S5, S5_noisy (~10 dB SNR pink noise), and S15,
plus exact sample-accurate <id>.timeline.json files and audio_generation_summary.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

EVAL_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = EVAL_ROOT / "data" / "scripts"
AUDIO_GEN_DIR = EVAL_ROOT / "data" / "audio_generated"
RUNS_DIR = EVAL_ROOT / "runs"

LINE_RE = re.compile(r"^(\d{3})\s*\|\s*([^:]+):\s*(.+)$")
GAP_SECONDS = 0.4


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _ffprobe_info(path: Path) -> dict[str, Any]:
    proc = subprocess.run(
        ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", str(path)],
        capture_output=True, text=True, check=True,
    )
    doc = json.loads(proc.stdout)
    st = next((s for s in doc.get("streams", []) if s.get("codec_type") == "audio"), {})
    fmt = doc.get("format", {})
    return {
        "duration_s": round(float(fmt.get("duration") or st.get("duration") or 0.0), 6),
        "sample_rate": int(st.get("sample_rate") or 0),
        "channels": int(st.get("channels") or 0),
        "codec_name": st.get("codec_name"),
        "size_bytes": path.stat().st_size,
    }


def _volumedetect(path: Path) -> dict[str, float | None]:
    proc = subprocess.run(
        ["ffmpeg", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    )
    m_mean = re.search(r"mean_volume:\s*([-0-9.]+)\s*dB", proc.stderr)
    m_max = re.search(r"max_volume:\s*([-0-9.]+)\s*dB", proc.stderr)
    return {
        "mean_volume_db": float(m_mean.group(1)) if m_mean else None,
        "max_volume_db": float(m_max.group(1)) if m_max else None,
    }


def _parse_script(script_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    md_path = SCRIPTS_DIR / f"{script_id}.md"
    gold_path = SCRIPTS_DIR / f"{script_id}.gold.json"
    gold = json.loads(gold_path.read_text(encoding="utf-8"))
    parsed_lines: list[dict[str, Any]] = []
    for raw in md_path.read_text(encoding="utf-8").splitlines():
        m = LINE_RE.match(raw.strip())
        if m:
            parsed_lines.append({
                "line": int(m.group(1)),
                "speaker": m.group(2).strip(),
                "text": m.group(3).strip(),
            })
    assert parsed_lines, f"No numbered lines parsed from {md_path}"
    return parsed_lines, gold


def _get_installed_voices() -> list[dict[str, Any]]:
    ps = (
        "Add-Type -AssemblyName System.Speech; "
        "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
        "$s.GetInstalledVoices() | Where-Object { $_.Enabled } | ForEach-Object { "
        "$v = $_.VoiceInfo; [PSCustomObject]@{Name=$v.Name; Culture=$v.Culture.Name; Gender=$v.Gender.ToString()} } | ConvertTo-Json -Compress"
    )
    proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, check=True)
    raw = json.loads(proc.stdout)
    return raw if isinstance(raw, list) else [raw]


def _synthesize_batch_ps(jobs: list[dict[str, str]]) -> None:
    """Synthesize all lines cleanly inside a single PowerShell SpeechSynthesizer process."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8") as tf:
        json.dump(jobs, tf, ensure_ascii=False)
        jobs_json_path = Path(tf.name)

    ps_script = f"""
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$jobs = Get-Content -Raw -Encoding UTF8 '{str(jobs_json_path).replace("'", "''")}' | ConvertFrom-Json
$synth = New-Object System.Speech.Synthesis.SpeechSynthesizer
foreach ($j in $jobs) {{
    $synth.SelectVoice($j.voice)
    $synth.Rate = [int]$j.rate
    $synth.SetOutputToWaveFile($j.out_wav)
    $synth.Speak($j.text)
    $synth.SetOutputToNull()
}}
$synth.Dispose()
"""
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], capture_output=True, text=True, check=True)
    finally:
        if jobs_json_path.exists():
            jobs_json_path.unlink()


def _make_silence_wav(out_path: Path, seconds: float) -> None:
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", "anullsrc=channel_layout=mono:sample_rate=16000",
            "-t", f"{seconds:.3f}",
            "-c:a", "pcm_s16le", "-ar", "16000", "-ac", "1",
            str(out_path),
        ],
        capture_output=True, text=True, check=True,
    )


def _generate_one_script(
    script_id: str,
    voice_map: dict[str, str],
    rate: int,
    tmp_dir: Path,
) -> dict[str, Any]:
    lines, gold = _parse_script(script_id)
    pause_after = {int(p["line"]): float(p["seconds"]) for p in gold.get("planned_pauses", [])}

    # Assign speaker voices deterministically
    unique_speakers: list[str] = []
    for ln in lines:
        if ln["speaker"] not in unique_speakers:
            unique_speakers.append(ln["speaker"])
    voices_list = list(voice_map.values())
    assert len(voices_list) >= 2, "Need at least 2 voices"
    spk_to_voice = {spk: voices_list[i % len(voices_list)] for i, spk in enumerate(unique_speakers)}

    raw_dir = tmp_dir / f"{script_id}_raw"
    resamp_dir = tmp_dir / f"{script_id}_16k"
    raw_dir.mkdir(parents=True, exist_ok=True)
    resamp_dir.mkdir(parents=True, exist_ok=True)

    jobs = []
    for ln in lines:
        raw_wav = raw_dir / f"line_{ln['line']:03d}.wav"
        jobs.append({
            "voice": spk_to_voice[ln["speaker"]],
            "rate": str(rate),
            "out_wav": str(raw_wav),
            "text": ln["text"],
        })
    _synthesize_batch_ps(jobs)

    # Resample each line to exact 16 kHz mono pcm_s16le so concat has zero rate mismatch
    gap_wav = resamp_dir / "gap_0_4.wav"
    _make_silence_wav(gap_wav, GAP_SECONDS)
    gap_dur = _ffprobe_info(gap_wav)["duration_s"]

    pause_wavs: dict[float, tuple[Path, float]] = {}
    for sec in sorted(set(pause_after.values())):
        pw = resamp_dir / f"pause_{str(sec).replace('.', '_')}.wav"
        _make_silence_wav(pw, sec)
        pause_wavs[sec] = (pw, _ffprobe_info(pw)["duration_s"])

    concat_files: list[Path] = []
    timeline_lines: list[dict[str, Any]] = []
    intentional_silences: list[dict[str, Any]] = []
    cursor = 0.0

    for idx, ln in enumerate(lines):
        raw_wav = raw_dir / f"line_{ln['line']:03d}.wav"
        clean_wav = resamp_dir / f"line_{ln['line']:03d}.wav"
        subprocess.run(
            ["ffmpeg", "-y", "-i", str(raw_wav), "-af", "volume=-6dB", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", str(clean_wav)],
            capture_output=True, text=True, check=True,
        )
        dur = _ffprobe_info(clean_wav)["duration_s"]
        start_s = round(cursor, 6)
        end_s = round(cursor + dur, 6)
        timeline_lines.append({
            "line": ln["line"],
            "speaker": ln["speaker"],
            "voice": spk_to_voice[ln["speaker"]],
            "text": ln["text"],
            "start_s": start_s,
            "end_s": end_s,
            "duration_s": round(dur, 6),
        })
        concat_files.append(clean_wav)
        cursor = end_s

        if idx < len(lines) - 1:
            if ln["line"] in pause_after:
                p_sec = pause_after[ln["line"]]
                pw, p_dur = pause_wavs[p_sec]
                concat_files.append(pw)
                intentional_silences.append({
                    "after_line": ln["line"],
                    "type": "planned_pause",
                    "start_s": round(cursor, 6),
                    "end_s": round(cursor + p_dur, 6),
                    "duration_s": round(p_dur, 6),
                })
                cursor = round(cursor + p_dur, 6)
            else:
                concat_files.append(gap_wav)
                intentional_silences.append({
                    "after_line": ln["line"],
                    "type": "inter_line_gap",
                    "start_s": round(cursor, 6),
                    "end_s": round(cursor + gap_dur, 6),
                    "duration_s": round(gap_dur, 6),
                })
                cursor = round(cursor + gap_dur, 6)

    concat_list_path = resamp_dir / "concat.txt"
    concat_list_path.write_text(
        "\n".join(f"file '{str(p).replace(chr(39), chr(39)*2)}'" for p in concat_files) + "\n",
        encoding="utf-8",
    )
    out_wav = AUDIO_GEN_DIR / f"{script_id}.wav"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_list_path), "-c:a", "pcm_s16le", "-ar", "16000", "-ac", "1", str(out_wav)],
        capture_output=True, text=True, check=True,
    )

    probe = _ffprobe_info(out_wav)
    vol = _volumedetect(out_wav)
    timeline = {
        "script_id": script_id,
        "audio_file": f"eval/data/audio_generated/{script_id}.wav",
        "sha256": _sha256_file(out_wav),
        "word_count": gold["word_count"],
        "speakers": spk_to_voice,
        "gap_seconds": GAP_SECONDS,
        "total_duration_s": probe["duration_s"],
        "planned_pauses": gold.get("planned_pauses", []),
        "intentional_silences": intentional_silences,
        "lines": timeline_lines,
    }
    tl_path = AUDIO_GEN_DIR / f"{script_id}.timeline.json"
    tl_path.write_text(json.dumps(timeline, indent=2) + "\n", encoding="utf-8")

    return {
        "id": script_id,
        "file": f"eval/data/audio_generated/{script_id}.wav",
        "timeline": f"eval/data/audio_generated/{script_id}.timeline.json",
        "word_count": gold["word_count"],
        "speakers": spk_to_voice,
        "probe": probe,
        "volumedetect": vol,
        "sha256": timeline["sha256"],
    }


def _generate_s5_noisy(s5_info: dict[str, Any], tmp_dir: Path) -> dict[str, Any]:
    s5_wav = AUDIO_GEN_DIR / "S5.wav"
    s5_tl = json.loads((AUDIO_GEN_DIR / "S5.timeline.json").read_text(encoding="utf-8"))
    dur_s = float(s5_info["probe"]["duration_s"])
    speech_mean_db = float(s5_info["volumedetect"]["mean_volume_db"])

    # Generate raw pink noise at amplitude=1.0 over same duration to measure its exact RMS mean_volume
    probe_noise = tmp_dir / "pink_probe.wav"
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", "anoisesrc=color=pink:sample_rate=16000:amplitude=1.0:seed=20261206",
            "-t", f"{dur_s:.6f}",
            "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le",
            str(probe_noise),
        ],
        capture_output=True, text=True, check=True,
    )
    noise_mean_db = float(_volumedetect(probe_noise)["mean_volume_db"])
    # Target SNR = 10 dB => desired noise mean_volume = speech_mean_db - 10 dB
    target_noise_db = speech_mean_db - 10.0
    gain = 10.0 ** ((target_noise_db - noise_mean_db) / 20.0)
    achieved_snr_db = speech_mean_db - target_noise_db

    # Mix speech + calibrated pink noise cleanly with weights=1 1 and normalize=0 (prevents -6dB speech drop!)
    out_noisy = AUDIO_GEN_DIR / "S5_noisy.wav"
    filter_expr = (
        f"anoisesrc=color=pink:sample_rate=16000:amplitude={gain:.6f}:seed=20261206,"
        f"atrim=0:{dur_s:.6f},asetpts=PTS-STARTPTS[n];"
        f"[0:a][n]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[out]"
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-i", str(s5_wav),
            "-filter_complex", filter_expr, "-map", "[out]",
            "-c:a", "pcm_s16le", "-ar", "16000", "-ac", "1",
            str(out_noisy),
        ],
        capture_output=True, text=True, check=True,
    )
    probe = _ffprobe_info(out_noisy)
    vol = _volumedetect(out_noisy)
    sha = _sha256_file(out_noisy)

    noisy_tl = dict(s5_tl)
    noisy_tl["script_id"] = "S5_noisy"
    noisy_tl["audio_file"] = "eval/data/audio_generated/S5_noisy.wav"
    noisy_tl["sha256"] = sha
    noisy_tl["noise_mix"] = {
        "source": "ffmpeg lavfi anoisesrc=color=pink:sample_rate=16000:seed=20261206",
        "speech_mean_volume_db": speech_mean_db,
        "unit_pink_noise_mean_volume_db": noise_mean_db,
        "noise_amplitude": round(gain, 6),
        "target_snr_db": round(achieved_snr_db, 2),
        "amix_params": "inputs=2:duration=first:dropout_transition=0:normalize=0",
    }
    (AUDIO_GEN_DIR / "S5_noisy.timeline.json").write_text(json.dumps(noisy_tl, indent=2) + "\n", encoding="utf-8")

    return {
        "id": "S5_noisy",
        "file": "eval/data/audio_generated/S5_noisy.wav",
        "timeline": "eval/data/audio_generated/S5_noisy.timeline.json",
        "word_count": s5_tl["word_count"],
        "speakers": s5_tl["speakers"],
        "probe": probe,
        "volumedetect": vol,
        "noise_mix": noisy_tl["noise_mix"],
        "sha256": sha,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Phase 4 TTS audio datasets and timelines.")
    parser.add_argument("--summary-out", default="")
    args = parser.parse_args()

    voices = _get_installed_voices()
    if len(voices) < 2:
        out = {
            "status": "BLOCKED",
            "reason": f"Fewer than 2 distinct installed Windows TTS voices ({len(voices)} found)",
            "installed_voices": voices,
        }
        print(json.dumps(out, indent=2))
        return 2

    # Prefer Microsoft Zira Desktop + Microsoft David Desktop
    voice_names = [v["Name"] for v in voices]
    voice_map = {
        "voice_0": next((n for n in voice_names if "Zira" in n), voice_names[0]),
        "voice_1": next((n for n in voice_names if "David" in n), voice_names[1]),
    }

    AUDIO_GEN_DIR.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path(tempfile.mkdtemp(prefix="meetiq_tts_"))
    try:
        j_info = _generate_one_script("J", voice_map, rate=0, tmp_dir=tmp_dir)
        s5_info = _generate_one_script("S5", voice_map, rate=0, tmp_dir=tmp_dir)
        s5n_info = _generate_s5_noisy(s5_info, tmp_dir=tmp_dir)
        s15_info = _generate_one_script("S15", voice_map, rate=0, tmp_dir=tmp_dir)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)

    summary = {
        "status": "OK",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "installed_voices": voices,
        "selected_voices": voice_map,
        "datasets": [j_info, s5_info, s5n_info, s15_info],
    }
    out_path = Path(args.summary_out) if args.summary_out else (AUDIO_GEN_DIR / "audio_generation_summary.json")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
