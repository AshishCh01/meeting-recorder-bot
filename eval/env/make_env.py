"""Generate env.json describing the MeetIQ benchmark environment (Phase 0, step 2).

Never reads or outputs API keys, passwords, tokens, or .env secret values.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import platform
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
BACKEND_DIR = ROOT / "backend"


def _run(cmd: list[str], cwd: Optional[Path] = None, timeout: int = 15) -> tuple[int, str, str]:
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


def _git_info() -> dict[str, Any]:
    _, sha, _ = _run(["git", "rev-parse", "HEAD"])
    _, short_sha, _ = _run(["git", "rev-parse", "--short", "HEAD"])
    _, origin_main_sha, _ = _run(["git", "rev-parse", "origin/main"])
    _, branch, _ = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"])
    _, status_out, _ = _run(["git", "status", "--porcelain"])
    dirty_lines = [line for line in status_out.splitlines() if line.strip()]
    return {
        "sha": sha or "N/A",
        "short_sha": short_sha or "N/A",
        "origin_main_sha": origin_main_sha or "N/A",
        "branch": branch or "N/A",
        "dirty": bool(dirty_lines),
        "dirty_entries": dirty_lines,
    }


def _cpu_info() -> dict[str, Any]:
    model = platform.processor() or "unknown"
    physical_cores: Optional[int] = None
    if platform.system() == "Windows":
        rc, out, _ = _run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance Win32_Processor | Select-Object -First 1 Name,NumberOfCores,NumberOfLogicalProcessors | ConvertTo-Json -Compress)",
            ]
        )
        if rc == 0 and out:
            try:
                data = json.loads(out)
                model = (data.get("Name") or model).strip()
                physical_cores = data.get("NumberOfCores")
            except json.JSONDecodeError:
                pass
    return {
        "model": model,
        "physical_cores": physical_cores,
        "logical_cores": os.cpu_count(),
    }


def _ram_info() -> dict[str, Any]:
    if platform.system() == "Windows":
        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [
                ("dwLength", ctypes.c_ulong),
                ("dwMemoryLoad", ctypes.c_ulong),
                ("ullTotalPhys", ctypes.c_ulonglong),
                ("ullAvailPhys", ctypes.c_ulonglong),
                ("ullTotalPageFile", ctypes.c_ulonglong),
                ("ullAvailPageFile", ctypes.c_ulonglong),
                ("ullTotalVirtual", ctypes.c_ulonglong),
                ("ullAvailVirtual", ctypes.c_ulonglong),
                ("sullAvailExtendedVirtual", ctypes.c_ulonglong),
            ]

        stat = MEMORYSTATUSEX()
        stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
        if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
            return {
                "total_bytes": stat.ullTotalPhys,
                "total_gb": round(stat.ullTotalPhys / (1024 ** 3), 2),
            }
    return {"total_bytes": None, "total_gb": None}


def _docker_versions() -> dict[str, Any]:
    _, docker_v, _ = _run(["docker", "--version"])
    _, compose_v, _ = _run(["docker", "compose", "version"])
    return {
        "docker": docker_v or "N/A",
        "docker_compose": compose_v or "N/A",
    }


def _container_details() -> dict[str, Any]:
    rc, ids_out, err = _run(["docker", "compose", "ps", "-a", "-q"])
    if rc != 0:
        return {"error": err or "docker compose ps failed", "services": {}, "resource_limits_set": None}

    container_ids = [line.strip() for line in ids_out.splitlines() if line.strip()]
    if not container_ids:
        return {"services": {}, "resource_limits_set": False}

    rc_insp, insp_out, err_insp = _run(["docker", "inspect", *container_ids], timeout=20)
    if rc_insp != 0:
        return {"error": err_insp or "docker inspect failed", "services": {}, "resource_limits_set": None}

    inspected = json.loads(insp_out)
    services: dict[str, Any] = {}
    any_limit_set = False

    for c in inspected:
        labels = (c.get("Config") or {}).get("Labels") or {}
        service = labels.get("com.docker.compose.service") or c.get("Name", "").lstrip("/")
        image_ref = (c.get("Config") or {}).get("Image") or ""
        image_id = c.get("Image") or ""
        repo_digests = []
        if image_id:
            rc_img, img_out, _ = _run(["docker", "image", "inspect", image_id, "--format", "{{json .RepoDigests}}"])
            if rc_img == 0 and img_out:
                try:
                    repo_digests = json.loads(img_out) or []
                except json.JSONDecodeError:
                    repo_digests = []

        host_cfg = c.get("HostConfig") or {}
        mem_limit = host_cfg.get("Memory") or 0
        nano_cpus = host_cfg.get("NanoCpus") or 0
        cpu_quota = host_cfg.get("CpuQuota") or 0
        shm_size = host_cfg.get("ShmSize") or 0
        if mem_limit > 0 or nano_cpus > 0 or cpu_quota > 0:
            any_limit_set = True

        net_ports = (c.get("NetworkSettings") or {}).get("Ports") or {}
        ports_mapped: dict[str, list[str]] = {}
        for container_port, bindings in net_ports.items():
            if bindings:
                ports_mapped[container_port] = [
                    f"{b.get('HostIp', '')}:{b.get('HostPort', '')}" for b in bindings
                ]
            else:
                ports_mapped[container_port] = []

        state = c.get("State") or {}
        services[service] = {
            "container_name": c.get("Name", "").lstrip("/"),
            "status": state.get("Status"),
            "running": state.get("Running"),
            "health": (state.get("Health") or {}).get("Status"),
            "image": image_ref,
            "image_id": image_id,
            "repo_digests": repo_digests,
            "ports": ports_mapped,
            "resource_limits": {
                "memory_bytes": mem_limit,
                "nano_cpus": nano_cpus,
                "cpu_quota": cpu_quota,
                "shm_size_bytes": shm_size,
            },
        }

    return {
        "services": services,
        "resource_limits_set": any_limit_set,
    }


def _runtimes() -> dict[str, Any]:
    _, py_host, _ = _run(["python", "--version"])
    venv_py = BACKEND_DIR / "venv" / "Scripts" / "python.exe"
    py_venv = "N/A"
    if venv_py.exists():
        _, py_venv, _ = _run([str(venv_py), "--version"])
    _, node_host, _ = _run(["node", "--version"])
    _, py_backend, _ = _run(["docker", "compose", "exec", "-T", "backend", "python", "--version"])
    _, pyjwt_backend, _ = _run(["docker", "compose", "exec", "-T", "backend", "python", "-c", "import jwt; print(jwt.__version__)"])
    _, node_bot, _ = _run(["docker", "compose", "exec", "-T", "meeting-bot", "node", "--version"])
    k6_exe = r"C:\Program Files\k6\k6.exe" if Path(r"C:\Program Files\k6\k6.exe").exists() else "k6"
    _, k6_ver, _ = _run([k6_exe, "version"])
    return {
        "python_host": py_host or platform.python_version(),
        "python_backend_venv": py_venv,
        "python_backend_container": py_backend or "N/A",
        "backend_pyjwt_version": pyjwt_backend or "N/A",
        "node_host": node_host or "N/A",
        "node_meeting_bot_container": node_bot or "N/A",
        "k6_version": k6_ver or "N/A",
    }


def _parse_nonsecret_env_overrides() -> dict[str, str]:
    """Read ONLY model/non-secret identifiers from backend/.env if overridden there."""
    allowed_keys = {
        "ENVIRONMENT",
        "GEMINI_MODEL",
        "GEMINI_EMBEDDING_MODEL",
        "RAG_AGENT_MODEL",
        "EMBEDDING_DIMENSIONS",
        "CHUNK_TARGET_TOKENS",
        "CHUNK_OVERLAP_TOKENS",
        "RETRIEVAL_TOP_K",
        "SARVAM_STT_MODEL",
        "SARVAM_CHAT_MODEL",
        "JINA_EMBEDDING_MODEL",
        "GROQ_CHAT_MODEL",
        "TRANSCRIPTION_USE_QUEUE",
        "BOT_DISPATCH_USE_QUEUE",
        "RATE_LIMIT_ENABLED",
        "JWT_LOCAL_VERIFICATION_ENABLED",
        "DB_POOL_SIZE",
        "DB_MAX_OVERFLOW",
        "DB_POOL_TIMEOUT_SECONDS",
        "EVAL_METRICS_ENABLED",
    }
    overrides: dict[str, str] = {}
    env_path = BACKEND_DIR / ".env"
    if not env_path.exists():
        return overrides
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        if key in allowed_keys:
            overrides[key] = v.strip().strip('"').strip("'")
    return overrides


def _read_config_defaults() -> dict[str, Any]:
    """Read default model identifiers and runtime knobs directly from backend/app/config.py."""
    config_text = (BACKEND_DIR / "app" / "config.py").read_text(encoding="utf-8")
    fields: dict[str, Any] = {}
    pattern = re.compile(r"^\s{4}([a-z0-9_]+)\s*:\s*[^=\n]+=\s*(.+?)(?:\s+#.*)?$", re.MULTILINE)
    for match in pattern.finditer(config_text):
        name, raw_val = match.group(1), match.group(2).strip()
        if "key" in name or "secret" in name or "password" in name or "token" in name or "dsn" in name or "url" in name:
            continue
        if raw_val.startswith('"') and raw_val.endswith('"'):
            fields[name] = raw_val[1:-1]
        elif raw_val in ("True", "False"):
            fields[name] = raw_val == "True"
        else:
            try:
                fields[name] = int(raw_val)
            except ValueError:
                try:
                    fields[name] = float(raw_val)
                except ValueError:
                    fields[name] = raw_val

    overrides = _parse_nonsecret_env_overrides()
    for env_k, env_v in overrides.items():
        fields[env_k.lower()] = env_v

    return {
        "tasks": {
            "transcription": {
                "primary": {"provider": "gemini", "model": fields.get("gemini_model")},
                "fallback": {
                    "provider": "sarvam",
                    "stt_model": fields.get("sarvam_stt_model"),
                    "analysis_chat_model": fields.get("sarvam_chat_model"),
                },
            },
            "summary": {
                "primary": {
                    "provider": "gemini",
                    "model": fields.get("gemini_model"),
                    "note": "Generated in the same structured Gemini call as transcription",
                },
                "fallback": {
                    "provider": "sarvam",
                    "model": fields.get("sarvam_chat_model"),
                },
            },
            "embeddings": {
                "primary": {
                    "provider": "gemini",
                    "model": fields.get("gemini_embedding_model"),
                    "dimensions": int(fields.get("embedding_dimensions", 768)),
                },
                "fallback": {
                    "provider": "jina",
                    "model": fields.get("jina_embedding_model"),
                    "dimensions": int(fields.get("embedding_dimensions", 768)),
                },
            },
            "chat": {
                "primary": {"provider": "gemini", "model": fields.get("rag_agent_model")},
                "fallback": {"provider": "groq", "model": fields.get("groq_chat_model")},
            },
        },
        "runtime_flags": {
            "environment": fields.get("environment"),
            "transcription_use_queue": fields.get("transcription_use_queue"),
            "bot_dispatch_use_queue": fields.get("bot_dispatch_use_queue"),
            "rate_limit_enabled": fields.get("rate_limit_enabled"),
            "jwt_local_verification_enabled": fields.get("jwt_local_verification_enabled"),
            "db_pool_size": fields.get("db_pool_size"),
            "db_max_overflow": fields.get("db_max_overflow"),
            "db_pool_timeout_seconds": fields.get("db_pool_timeout_seconds"),
            "eval_metrics_enabled": fields.get("eval_metrics_enabled"),
        },
    }


def _ports_summary(containers_info: dict[str, Any]) -> dict[str, Any]:
    ports: dict[str, Any] = {}
    for svc, info in (containers_info.get("services") or {}).items():
        ports[svc] = info.get("ports") or {}
    return ports


def _mask_proxy_url(raw: str) -> str:
    """Return scheme://host:port only, stripping any embedded credentials."""
    if not raw:
        return ""
    parsed = urlparse(raw if "://" in raw else f"http://{raw}")
    host = parsed.hostname or ""
    port = f":{parsed.port}" if parsed.port else ""
    scheme = f"{parsed.scheme}://" if parsed.scheme else ""
    return f"{scheme}{host}{port}" if host else "<unparsed>"


def _time_sync_info() -> dict[str, Any]:
    """Record OS time-sync service state, sync source, and measured offset in seconds."""
    if platform.system() != "Windows":
        rc, out, err = _run(["timedatectl", "status"], timeout=10)
        return {"service_running": rc == 0, "sync_source": None, "offset_seconds": None, "raw_status": out or err}

    rc_svc, svc_out, _ = _run(
        ["powershell", "-NoProfile", "-Command", "(Get-Service w32time).Status"],
        timeout=10,
    )
    service_running = rc_svc == 0 and svc_out.strip().lower() == "running"

    rc_q, q_out, q_err = _run(["w32tm", "/query", "/status"], timeout=10)
    sync_source: Optional[str] = None
    if rc_q == 0:
        for line in q_out.splitlines():
            if line.lower().startswith("source:"):
                sync_source = line.split(":", 1)[1].strip() or None
                break

    rc_s, s_out, s_err = _run(
        ["w32tm", "/stripchart", "/computer:time.windows.com", "/samples:5", "/dataonly"],
        timeout=20,
    )
    samples = [float(m) for m in re.findall(r"([+-]\d+\.\d+)s", s_out)] if rc_s == 0 else []
    mean_offset = round(sum(samples) / len(samples), 6) if samples else None
    max_abs = round(max(abs(x) for x in samples), 6) if samples else None
    return {
        "service": "w32time",
        "service_running": service_running,
        "sync_source": sync_source,
        "stripchart_target": "time.windows.com",
        "samples_seconds": samples,
        "offset_seconds": mean_offset,
        "max_abs_offset_seconds": max_abs,
        "query_status_error": None if rc_q == 0 else (q_out or q_err),
        "stripchart_error": None if rc_s == 0 else (s_out or s_err),
    }


def _proxy_env() -> dict[str, Any]:
    out: dict[str, Any] = {}
    for var in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        val = os.environ.get(var) or os.environ.get(var.lower()) or ""
        if not val:
            out[var] = None
        elif var == "NO_PROXY":
            out[var] = val
        else:
            out[var] = _mask_proxy_url(val)
    return out


def build_env() -> dict[str, Any]:
    now_local = datetime.now().astimezone()
    now_utc = now_local.astimezone(timezone.utc)
    containers_info = _container_details()
    return {
        "environment_name": "ENV-LOCAL",
        "date": now_local.strftime("%Y-%m-%d"),
        "timestamp_local": now_local.isoformat(),
        "timestamp_utc": now_utc.isoformat(),
        "timezone": str(now_local.tzinfo),
        "utc_offset": now_local.strftime("%z"),
        "git": _git_info(),
        "os": {
            "system": platform.system(),
            "release": platform.release(),
            "version": platform.version(),
            "platform": platform.platform(),
            "machine": platform.machine(),
        },
        "cpu": _cpu_info(),
        "ram": _ram_info(),
        "docker_versions": _docker_versions(),
        "docker_resource_limits_set": containers_info.get("resource_limits_set"),
        "containers": containers_info.get("services"),
        "ports_used": _ports_summary(containers_info),
        "runtimes": _runtimes(),
        "time_sync": _time_sync_info(),
        "proxy": _proxy_env(),
        "ai_config": _read_config_defaults(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate env.json for MeetIQ evaluation runs.")
    parser.add_argument("--out", required=True, help="Output path for env.json")
    args = parser.parse_args()

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = build_env()
    out_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"Wrote {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
