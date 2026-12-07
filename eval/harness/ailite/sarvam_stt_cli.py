"""Direct Sarvam Batch STT helper for Part 2 provider comparison (run under backend/venv)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

from sarvamai import SarvamAI


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: sarvam_stt_cli.py <audio_path> [language_code]", file=sys.stderr)
        return 2
    audio_path = sys.argv[1]
    lang = sys.argv[2] if len(sys.argv) > 2 else "en-IN"
    key = (os.environ.get("SARVAM_API_KEY") or "").strip().strip('"').strip("'")
    if not key:
        raise RuntimeError("SARVAM_API_KEY missing")

    t0 = time.perf_counter()
    client = SarvamAI(api_subscription_key=key)
    job = client.speech_to_text_job.create_job(
        model="saaras:v3",
        mode="transcribe",
        language_code=lang,
        with_diarization=True,
    )
    job.upload_files(file_paths=[audio_path])
    job.start()
    job.wait_until_complete(poll_interval=5, timeout=420)
    res = job.get_file_results()
    if res.get("failed"):
        f0 = res["failed"][0]
        raise RuntimeError(f"Sarvam job failed for {f0.get('file_name')}: {f0.get('error_message')}")

    with tempfile.TemporaryDirectory() as out_dir:
        job.download_outputs(output_dir=out_dir)
        jsons = list(Path(out_dir).rglob("*.json"))
        if not jsons:
            raise FileNotFoundError("No JSON output downloaded from Sarvam batch STT")
        doc = json.loads(jsons[0].read_text(encoding="utf-8"))

    dt_s = round(time.perf_counter() - t0, 3)
    print(json.dumps({
        "status": "ok",
        "model": "saaras:v3",
        "wall_seconds": dt_s,
        "result": doc,
    }))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
