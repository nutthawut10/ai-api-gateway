#!/usr/bin/env python3
"""
AI API Gateway — Outbound WebSocket Local LLM Worker (Ollama)
Connects a local Ollama instance behind NAT/Firewall securely outbound over WSS
to https://ai.nutthawut.dev with zero inbound ports required.

Quick Start:
    pip install websockets httpx
    set NODE_SECRET=ndsec_...
    python local-llm-worker.py
"""

import asyncio
import base64
import ctypes
from datetime import datetime
import getpass
import json
import logging
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import time
from typing import Any

import httpx
import websockets

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("local-llm-worker")

GATEWAY_WS_URL = os.environ.get("GATEWAY_WS_URL", "wss://ai.nutthawut.dev/internal/nodes/ws").strip()
NODE_SECRET = os.environ.get("NODE_SECRET", "").strip()
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434").strip().rstrip("/")
NODE_TYPE = os.environ.get("NODE_TYPE", "local").strip().lower() or "local"
GOOGLE_ACCOUNT = os.environ.get("GOOGLE_ACCOUNT", "").strip()
STARTED_AT = time.time()


def collect_hardware_telemetry() -> tuple[str, int, int]:
    """Return (gpu_or_cpu_name, mem_used_mb, mem_total_mb)."""
    # 1. Try NVIDIA GPU first
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader,nounits"],
            text=True,
            timeout=3,
            stderr=subprocess.DEVNULL,
        ).strip()
        if out:
            line = out.splitlines()[0]
            name, used, total = [x.strip() for x in line.split(",")]
            return name, int(float(used)), int(float(total))
    except Exception:
        pass

    cores = os.cpu_count() or 1
    label = f"CPU ({cores} cores) • Local Ollama"

    # 2. Windows RAM via GlobalMemoryStatusEx (instant, no subprocess)
    if platform.system() == "Windows":
        try:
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
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
                total_mb = int(stat.ullTotalPhys / (1024 * 1024))
                used_mb = int((stat.ullTotalPhys - stat.ullAvailPhys) / (1024 * 1024))
                return label, used_mb, total_mb
        except Exception:
            pass

    # 3. Linux /proc/meminfo fallback
    try:
        meminfo: dict[str, int] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    num = v.strip().split()[0]
                    if num.isdigit():
                        meminfo[k.strip()] = int(num)
        total_kb = meminfo.get("MemTotal", 0)
        avail_kb = meminfo.get("MemAvailable", meminfo.get("MemFree", 0))
        if total_kb > 0:
            return label, int(max(0, total_kb - avail_kb) / 1024), int(total_kb / 1024)
    except Exception:
        pass

    return label, 0, 0


async def fetch_ollama_models(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    resp = await client.get(f"{OLLAMA_URL}/api/tags", timeout=10.0)
    resp.raise_for_status()
    data = resp.json()
    raw_models = data.get("models") if isinstance(data, dict) else []
    models: list[dict[str, Any]] = []
    for m in raw_models or []:
        if not isinstance(m, dict):
            continue
        details = m.get("details") if isinstance(m.get("details"), dict) else {}
        size_bytes = int(m.get("size") or 0)
        models.append(
            {
                "name": str(m.get("name") or ""),
                "size_gb": round(size_bytes / (1024 ** 3), 2),
                "family": str(details.get("family") or ""),
                "parameter_size": str(details.get("parameter_size") or ""),
                "modified_at": str(m.get("modified_at") or ""),
            }
        )
    return models


async def handle_command(client: httpx.AsyncClient, action: str, payload: dict[str, Any]) -> Any:
    if action == "ping":
        t0 = time.perf_counter()
        models = await fetch_ollama_models(client)
        latency = round((time.perf_counter() - t0) * 1000.0, 1)
        return {
            "ok": True,
            "latency_ms": latency,
            "models": models,
            "supported_models": ",".join(m["name"] for m in models if m["name"]),
        }

    if action == "list_models":
        models = await fetch_ollama_models(client)
        return {
            "models": models,
            "supported_models": ",".join(m["name"] for m in models if m["name"]),
        }

    if action == "pull_model":
        model = str(payload.get("model") or "").strip()
        if not model:
            raise ValueError("Missing model name")
        log.info("Pulling Ollama model: %s ...", model)
        resp = await client.post(
            f"{OLLAMA_URL}/api/pull",
            json={"name": model, "stream": False},
            timeout=600.0,
        )
        resp.raise_for_status()
        res_data = resp.json() if resp.content else {"status": "success"}
        models = await fetch_ollama_models(client)
        return {
            "ok": True,
            "model": model,
            "status": str(res_data.get("status") or "success"),
            "models": models,
            "supported_models": ",".join(m["name"] for m in models if m["name"]),
        }

    if action == "delete_model":
        model = str(payload.get("model") or "").strip()
        if not model:
            raise ValueError("Missing model name")
        log.info("Deleting Ollama model: %s", model)
        resp = await client.request(
            "DELETE",
            f"{OLLAMA_URL}/api/delete",
            json={"name": model},
            timeout=30.0,
        )
        resp.raise_for_status()
        models = await fetch_ollama_models(client)
        return {
            "ok": True,
            "model": model,
            "models": models,
            "supported_models": ",".join(m["name"] for m in models if m["name"]),
        }

    if action == "warmup_model":
        model = str(payload.get("model") or "").strip()
        if not model:
            raise ValueError("Missing model name")
        t0 = time.perf_counter()
        resp = await client.post(
            f"{OLLAMA_URL}/api/generate",
            json={"model": model, "prompt": "", "keep_alive": "10m", "stream": False},
            timeout=120.0,
        )
        resp.raise_for_status()
        return {
            "ok": True,
            "model": model,
            "latency_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if action == "chat_completions":
        body = dict(payload)
        body["stream"] = False
        # Auto-pick first installed model if requested model isn't installed
        models = await fetch_ollama_models(client)
        installed_names = [m["name"] for m in models if m["name"]]
        req_model = str(body.get("model") or "").strip()
        if installed_names and req_model not in installed_names:
            # Check prefix match (e.g. "qwen2.5" -> "qwen2.5:1.5b")
            matched = next((n for n in installed_names if n.startswith(req_model + ":") or n == req_model), None)
            body["model"] = matched or installed_names[0]

        resp = await client.post(
            f"{OLLAMA_URL}/v1/chat/completions",
            json=body,
            timeout=120.0,
        )
        resp.raise_for_status()
        return resp.json()

    if action == "inspect_system":
        gpu_name, mem_used, mem_total = await asyncio.to_thread(collect_hardware_telemetry)
        disk_info = {}
        try:
            du = shutil.disk_usage(os.path.abspath(os.sep))
            disk_info = {
                "used_gb": round(du.used / (1024 ** 3), 2),
                "total_gb": round(du.total / (1024 ** 3), 2),
                "percent": round((du.used / max(du.total, 1)) * 100.0, 1),
            }
        except Exception:
            pass
        ollama_ps: list[dict[str, Any]] = []
        try:
            ps_resp = await client.get(f"{OLLAMA_URL}/api/ps", timeout=5.0)
            if ps_resp.status_code == 200:
                ps_data = ps_resp.json()
                ollama_ps = ps_data.get("models") if isinstance(ps_data, dict) else []
        except Exception:
            pass
        return {
            "ok": True,
            "hostname": socket.gethostname(),
            "os_user": getpass.getuser(),
            "os_info": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "gpu_info": gpu_name,
            "cpu_cores": os.cpu_count() or 1,
            "ram_used_mb": mem_used,
            "ram_total_mb": mem_total,
            "disk_info": disk_info,
            "ollama_ps": ollama_ps,
            "python_version": platform.python_version(),
            "google_account": GOOGLE_ACCOUNT,
            "node_type": NODE_TYPE,
            "uptime_seconds": int(time.time() - STARTED_AT),
        }

    if action == "exec_cmd":
        cmd = str(payload.get("command") or "").strip()
        if not cmd:
            raise ValueError("Missing command")
        t0 = time.perf_counter()
        proc = await asyncio.create_subprocess_shell(
            cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        except asyncio.TimeoutError:
            try:
                proc.kill()
            except Exception:
                pass
            raise TimeoutError("Command timed out after 30s")
        max_out = 16 * 1024
        return {
            "ok": proc.returncode == 0,
            "exit_code": int(proc.returncode or 0),
            "stdout": (stdout_b or b"")[:max_out].decode("utf-8", errors="replace"),
            "stderr": (stderr_b or b"")[:max_out].decode("utf-8", errors="replace"),
            "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        }

    if action == "list_files":
        raw_path = str(payload.get("path") or "").strip()
        if not raw_path:
            target = Path("/content") if Path("/content").is_dir() else Path.cwd()
        elif raw_path in ("~", "HOME"):
            target = Path.home()
        else:
            target = Path(os.path.expanduser(raw_path))
        target = target.resolve()
        if not target.exists():
            raise ValueError(f"ไม่พบโฟลเดอร์: {target}")
        if not target.is_dir():
            target = target.parent

        entries: list[dict[str, Any]] = []
        try:
            for item in target.iterdir():
                try:
                    st = item.stat()
                    is_dir = item.is_dir()
                    entries.append(
                        {
                            "name": item.name,
                            "path": str(item),
                            "is_dir": is_dir,
                            "size": 0 if is_dir else int(st.st_size),
                            "modified": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                        }
                    )
                except Exception:
                    continue
        except PermissionError as e:
            raise PermissionError(f"ไม่มีสิทธิ์เข้าถึงโฟลเดอร์: {target}") from e

        entries.sort(key=lambda e: (0 if e["is_dir"] else 1, e["name"].lower()))
        return {
            "ok": True,
            "path": str(target),
            "parent": str(target.parent),
            "entries": entries[:300],
        }

    if action == "read_file":
        raw_path = str(payload.get("path") or "").strip()
        if not raw_path:
            raise ValueError("กรุณาระบุ path ของไฟล์")
        fpath = Path(os.path.expanduser(raw_path)).resolve()
        if not fpath.exists() or not fpath.is_file():
            raise ValueError(f"ไม่พบไฟล์: {fpath}")
        max_bytes = 200 * 1024
        size = int(fpath.stat().st_size)
        raw = fpath.read_bytes()[:max_bytes]
        content = raw.decode("utf-8", errors="replace")
        if size > max_bytes:
            content += f"\n\n... [truncated at 200 KB of {size:,} bytes]"

        ext = fpath.suffix.lower()
        lang_map = {
            ".py": "python",
            ".js": "javascript",
            ".mjs": "javascript",
            ".ts": "typescript",
            ".tsx": "typescript",
            ".jsx": "javascript",
            ".html": "html",
            ".css": "css",
            ".json": "json",
            ".ipynb": "jupyter",
            ".sql": "sql",
            ".sh": "bash",
            ".ps1": "powershell",
            ".md": "markdown",
            ".yml": "yaml",
            ".yaml": "yaml",
            ".env": "dotenv",
            ".txt": "text",
        }
        res: dict[str, Any] = {
            "ok": True,
            "path": str(fpath),
            "name": fpath.name,
            "size": size,
            "language": lang_map.get(ext, "text"),
            "content": content,
        }
        if ext == ".ipynb":
            try:
                nb = json.loads(fpath.read_bytes()[:2 * 1024 * 1024].decode("utf-8", errors="replace"))
                cells_out = []
                for c in nb.get("cells") or []:
                    if not isinstance(c, dict):
                        continue
                    src = c.get("source", "")
                    src_str = "".join(src) if isinstance(src, list) else str(src)
                    cells_out.append({"cell_type": str(c.get("cell_type") or "code"), "source": src_str})
                res["cells"] = cells_out
            except Exception:
                pass
        return res

    if action == "ocr_extract":
        models = await fetch_ollama_models(client)
        vision = next(
            (m["name"] for m in models if any(k in m["name"].lower() for k in ("vision", "llava", "vl", "minicpm", "gemma3", "ocr"))),
            None,
        )
        image_b64 = str(payload.get("image_base64") or "")
        if not vision or not image_b64:
            return {
                "ok": False,
                "text": "",
                "message": "ไม่พบ Vision/OCR Model ใน Ollama เครื่องนี้ (ลอง Pull โมเดลเช่น llava หรือ qwen2.5vl ในหน้า Nodes)",
            }
        # Strip data URL prefix if present
        if "," in image_b64:
            image_b64 = image_b64.split(",", 1)[1]
        # Validate base64
        base64.b64decode(image_b64[:64] + "===", validate=False)
        resp = await client.post(
            f"{OLLAMA_URL}/api/generate",
            json={
                "model": vision,
                "prompt": "Extract all visible text from this image accurately. Return only the extracted text.",
                "images": [image_b64],
                "stream": False,
            },
            timeout=120.0,
        )
        resp.raise_for_status()
        data = resp.json()
        return {"ok": True, "model": vision, "text": str(data.get("response") or "")}

    raise ValueError(f"Unknown worker action: {action}")


async def send_heartbeat(ws: Any, client: httpx.AsyncClient) -> None:
    gpu_name, mem_used, mem_total = await asyncio.to_thread(collect_hardware_telemetry)
    try:
        models = await fetch_ollama_models(client)
        models_csv = ",".join(m["name"] for m in models if m["name"])
    except Exception:
        models_csv = ""
    await ws.send(
        json.dumps(
            {
                "type": "heartbeat",
                "tunnel_url": "ws://connected",
                "gpu_name": gpu_name,
                "vram_used_mb": mem_used,
                "vram_total_mb": mem_total,
                "supported_models": models_csv,
                "uptime_seconds": int(time.time() - STARTED_AT),
                "node_type": NODE_TYPE,
                "google_account": GOOGLE_ACCOUNT,
                "os_user": getpass.getuser(),
                "hostname": socket.gethostname(),
            },
            ensure_ascii=False,
        )
    )


async def run_worker() -> None:
    if not NODE_SECRET:
        log.error("NODE_SECRET environment variable is required (e.g. ndsec_...).")
        sys.exit(1)

    sep = "&" if "?" in GATEWAY_WS_URL else "?"
    ws_url = f"{GATEWAY_WS_URL}{sep}secret={NODE_SECRET}"
    backoff = 2

    async with httpx.AsyncClient() as client:
        while True:
            try:
                log.info("Connecting to AI Gateway (%s) [Ollama=%s]...", GATEWAY_WS_URL, OLLAMA_URL)
                async with websockets.connect(
                    ws_url,
                    ping_interval=20,
                    ping_timeout=20,
                    max_size=32 * 1024 * 1024,
                ) as ws:
                    backoff = 2
                    await send_heartbeat(ws, client)
                    log.info("Connected! Ready to serve Local Ollama LLM requests.")

                    async def hb_loop():
                        while True:
                            await asyncio.sleep(15)
                            try:
                                await send_heartbeat(ws, client)
                            except Exception:
                                break

                    hb_task = asyncio.create_task(hb_loop())
                    send_lock = asyncio.Lock()

                    async def _dispatch_request(msg: dict[str, Any]) -> None:
                        req_id = msg.get("req_id")
                        action = str(msg.get("action") or "")
                        payload = msg.get("payload") or {}
                        try:
                            data = await handle_command(client, action, payload)
                            resp = {"type": "response", "req_id": req_id, "ok": True, "data": data}
                        except Exception as e:
                            resp = {"type": "response", "req_id": req_id, "ok": False, "error": str(e)}
                        async with send_lock:
                            await ws.send(json.dumps(resp, ensure_ascii=False))

                    try:
                        async for raw in ws:
                            msg = json.loads(raw)
                            mtype = msg.get("type")
                            if mtype == "ping":
                                async with send_lock:
                                    await ws.send(json.dumps({"type": "pong"}))
                            elif mtype == "request":
                                asyncio.create_task(_dispatch_request(msg))
                    finally:
                        hb_task.cancel()
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning("Worker disconnected: %s — reconnecting in %ss...", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)


if __name__ == "__main__":
    try:
        asyncio.run(run_worker())
    except KeyboardInterrupt:
        log.info("Local LLM Worker stopped.")
