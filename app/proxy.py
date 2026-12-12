from pathlib import Path
import json
import time
from typing import Any, AsyncIterator, Optional

import httpx

from app.config import BASE_DIR, PUBLIC_GATEWAY_URL
from app.database import db_session, get_all_settings, now_str

_RR_COUNTER = 0


def generate_colab_notebook_json(
    node_name: str,
    google_account: str = "",
    gateway_ws_url: str = "wss://ai.nutthawut.dev/internal/nodes/ws",
    default_model: str = "qwen2.5:7b",
) -> str:
    """Build a valid, 1-click ready-to-run Google Colab .ipynb notebook with Ollama + full WS worker."""
    worker_file = BASE_DIR / "local-llm-worker.py"
    worker_src = worker_file.read_text(encoding="utf-8") if worker_file.exists() else ""
    # Strip CLI __main__ block so Colab runs `await run_worker()` natively on its existing event loop
    if 'if __name__ == "__main__":' in worker_src:
        worker_src = worker_src.split('if __name__ == "__main__":')[0].rstrip()

    cell1_md = [
        f"# AI API Gateway — Google Colab GPU Worker (`{node_name}`)\n",
        "\n",
        f"- **Gateway**: `{PUBLIC_GATEWAY_URL}`\n",
        f"- **Google Account**: `{google_account or 'Any'}`\n",
        "- **Capabilities**: `chat_completions`, `list_models`, `pull_model`, `delete_model`, `warmup_model`, `inspect_system`, `exec_cmd`, `list_files`, `read_file`\n",
        "\n",
        "### Quick Start\n",
        "1. Select **Runtime -> Change runtime type -> T4 / L4 / A100 GPU**.\n",
        "2. Run **Cell 2** to install Ollama & pull the default model.\n",
        "3. Paste your `NODE_SECRET` (`ndsec_...`) in **Cell 3** and run it to connect live to `https://ai.nutthawut.dev`!\n",
    ]

    cell2_code = [
        "# Cell 2: Install system deps (zstd/pciutils) + Ollama + Worker deps & pull default model\n",
        "!apt-get -qq update -y && apt-get -qq install -y zstd pciutils\n",
        "!command -v ollama >/dev/null 2>&1 || curl -fsSL https://ollama.com/install.sh | sh\n",
        "!pip -q install websockets httpx\n",
        "import shutil, subprocess, time, urllib.request\n",
        "if not shutil.which('ollama'):\n",
        "    raise RuntimeError('Ollama installation failed — check apt/curl output above')\n",
        "subprocess.Popen(['ollama', 'serve'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n",
        "for _ in range(30):\n",
        "    try:\n",
        "        urllib.request.urlopen('http://127.0.0.1:11434/api/tags', timeout=2)\n",
        "        break\n",
        "    except Exception:\n",
        "        time.sleep(1)\n",
        f"!ollama pull {default_model}\n",
        "!ollama list\n",
    ]

    cell3_header = (
        "# Cell 3: Configure & launch Outbound WebSocket Worker -> AI API Gateway\n"
        "import os\n"
        f'os.environ["GATEWAY_WS_URL"] = "{gateway_ws_url}"\n'
        'os.environ["NODE_SECRET"] = "PASTE_YOUR_NODE_SECRET_HERE"  # <-- Paste ndsec_... from AI Gateway\n'
        'os.environ["NODE_TYPE"] = "colab"\n'
        f'os.environ["GOOGLE_ACCOUNT"] = "{google_account}"\n'
        'os.environ["OLLAMA_URL"] = "http://127.0.0.1:11434"\n\n'
    )
    cell3_full = cell3_header + worker_src + "\n\n# Run worker on Colab's active asyncio event loop\nawait run_worker()\n"

    nb = {
        "nbformat": 4,
        "nbformat_minor": 5,
        "metadata": {
            "colab": {
                "name": f"colab-{node_name}.ipynb",
                "provenance": [],
                "gpuType": "T4",
            },
            "kernelspec": {
                "name": "python3",
                "display_name": "Python 3",
            },
            "language_info": {
                "name": "python",
            },
            "accelerator": "GPU",
        },
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": cell1_md},
            {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": cell2_code},
            {
                "cell_type": "code",
                "execution_count": None,
                "metadata": {},
                "outputs": [],
                "source": [line + "\n" for line in cell3_full.splitlines()],
            },
        ],
    }
    return json.dumps(nb, ensure_ascii=False, indent=2)


def generate_colab_worker_snippet(
    node_name: str,
    node_secret: str,
    gateway_url: str = PUBLIC_GATEWAY_URL,
    google_account: str = "",
) -> str:
    """Return a ready-to-run Google Colab cell that starts a local AI worker + Cloudflare Quick Tunnel + heartbeat."""
    gw = (gateway_url or PUBLIC_GATEWAY_URL).rstrip("/")
    return f'''# ============================================================
# AI API Gateway — One-Click Google Colab Worker ({node_name})
# Paste & Run this cell in Google Colab (T4 / L4 / A100 GPU)
# ============================================================
!pip -q install fastapi uvicorn httpx nest-asyncio
!wget -q https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64 -O /usr/local/bin/cloudflared && chmod +x /usr/local/bin/cloudflared

import os, re, time, json, getpass, socket, subprocess, threading, httpx, uvicorn, nest_asyncio
from fastapi import FastAPI, Request

GATEWAY_URL = "{gw}"
NODE_NAME = "{node_name}"
NODE_SECRET = "{node_secret}"
NODE_TYPE = "colab"
GOOGLE_ACCOUNT = "{google_account}"
SUPPORTED_MODELS = "qwen2.5-7b,llama-3.1-8b,typhoon-ocr"
LOCAL_PORT = 8000

app = FastAPI(title=f"Colab Worker: {{NODE_NAME}}")
STARTED_AT = time.time()

@app.get("/health")
def health():
    return {{"ok": True, "node": NODE_NAME, "uptime": int(time.time() - STARTED_AT)}}

@app.post("/v1/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    # Replace this demo handler with your local vLLM / Ollama / Transformers inference call
    model = body.get("model", "qwen2.5-7b")
    msgs = body.get("messages", [])
    last_msg = msgs[-1].get("content", "") if msgs else ""
    reply = f"[{{NODE_NAME}} / {{model}}] Received: {{last_msg}}"
    return {{
        "id": f"chatcmpl-{{int(time.time())}}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "choices": [{{"index": 0, "message": {{"role": "assistant", "content": reply}}, "finish_reason": "stop"}}],
        "usage": {{"prompt_tokens": len(str(last_msg).split()), "completion_tokens": len(reply.split()), "total_tokens": len(str(last_msg).split()) + len(reply.split())}},
    }}

def get_gpu_info():
    try:
        out = subprocess.check_output(
            ["nvidia-smi", "--query-gpu=name,memory.used,memory.total", "--format=csv,noheader,nounits"],
            text=True,
        ).strip().splitlines()[0]
        name, used, total = [x.strip() for x in out.split(",")]
        return name, int(float(used)), int(float(total))
    except Exception:
        return "Colab CPU/GPU", 0, 15360

# Start Cloudflare Quick Tunnel
tunnel_proc = subprocess.Popen(
    ["cloudflared", "tunnel", "--url", f"http://127.0.0.1:{{LOCAL_PORT}}", "--no-autoupdate"],
    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
)
tunnel_url = ""
for line in tunnel_proc.stdout:
    m = re.search(r"(https://[a-zA-Z0-9-]+\\.trycloudflare\\.com)", line)
    if m:
        tunnel_url = m.group(1)
        print("Tunnel ready:", tunnel_url)
        break

def heartbeat_loop():
    while True:
        try:
            gpu_name, v_used, v_total = get_gpu_info()
            httpx.post(
                f"{{GATEWAY_URL}}/internal/nodes/heartbeat",
                headers={{"X-Node-Secret": NODE_SECRET}},
                json={{
                    "tunnel_url": tunnel_url,
                    "gpu_name": gpu_name,
                    "vram_used_mb": v_used,
                    "vram_total_mb": v_total,
                    "supported_models": SUPPORTED_MODELS,
                    "uptime_seconds": int(time.time() - STARTED_AT),
                    "node_type": NODE_TYPE,
                    "google_account": GOOGLE_ACCOUNT,
                    "os_user": getpass.getuser(),
                    "hostname": socket.gethostname(),
                }},
                timeout=10.0,
            )
        except Exception as e:
            print("Heartbeat error:", e)
        time.sleep(20)

threading.Thread(target=heartbeat_loop, daemon=True).start()
nest_asyncio.apply()
uvicorn.run(app, host="127.0.0.1", port=LOCAL_PORT)
'''


def select_online_nodes(
    model_name: str = "",
    require_ocr: bool = False,
    target_type: str = "auto",
) -> list[dict[str, Any]]:
    """Return ONLINE Colab/Local nodes ordered by configured load-balancing strategy."""
    global _RR_COUNTER
    settings = get_all_settings()
    strategy = (settings.get("lb_strategy") or "least_latency").strip().lower()

    with db_session() as conn:
        rows = conn.execute(
            "SELECT * FROM colab_nodes WHERE status='ONLINE' AND tunnel_url != '' ORDER BY priority ASC, latency_ms ASC, id ASC"
        ).fetchall()
    nodes = [dict(r) for r in rows]
    if not nodes:
        return []

    tt = (target_type or "auto").strip().lower()
    if tt in ("local", "colab"):
        nodes = [n for n in nodes if str(n.get("node_type") or "colab").lower() == tt]
        if not nodes:
            return []

    if require_ocr:
        ocr_nodes = [n for n in nodes if "ocr" in str(n.get("supported_models") or "").lower()]
        if ocr_nodes:
            nodes = ocr_nodes
    elif model_name:
        ml = model_name.strip().lower()
        matching = [
            n
            for n in nodes
            if not n.get("supported_models")
            or ml in [m.strip().lower() for m in str(n.get("supported_models") or "").split(",")]
        ]
        if matching:
            nodes = matching

    if strategy == "round_robin" and len(nodes) > 1:
        offset = _RR_COUNTER % len(nodes)
        _RR_COUNTER += 1
        nodes = nodes[offset:] + nodes[:offset]

    return nodes


def log_gateway_request(
    *,
    api_key_id: Optional[int],
    user_id: Optional[int],
    node_id: Optional[int],
    endpoint: str,
    model_name: str,
    status_code: int,
    latency_ms: float,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    request_preview: str = "",
    response_preview: str = "",
    error_message: str = "",
    client_ip: str = "",
) -> None:
    try:
        with db_session() as conn:
            conn.execute(
                """
                INSERT INTO request_logs (
                    api_key_id, user_id, node_id, endpoint, model_name,
                    status_code, latency_ms, prompt_tokens, completion_tokens,
                    request_preview, response_preview, error_message, client_ip, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    api_key_id,
                    user_id,
                    node_id,
                    endpoint,
                    model_name[:120],
                    int(status_code),
                    round(float(latency_ms), 2),
                    int(prompt_tokens),
                    int(completion_tokens),
                    request_preview[:1500],
                    response_preview[:1500],
                    error_message[:1500],
                    client_ip[:64],
                    now_str(),
                ),
            )
    except Exception:
        pass


async def call_gemini_fallback(body: dict[str, Any], api_key: str) -> tuple[int, dict[str, Any]]:
    """Optional external fallback to Gemini OpenAI-compatible endpoint when 0 Colab nodes are online."""
    payload = dict(body)
    payload["stream"] = False
    if not str(payload.get("model") or "").startswith("gemini"):
        payload["model"] = "gemini-2.0-flash"
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(
            "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json=payload,
        )
        try:
            data = resp.json()
        except Exception:
            data = {"error": {"message": resp.text[:500]}}
        return resp.status_code, data


async def stream_colab_chat(
    tunnel_url: str,
    body: dict[str, Any],
    *,
    api_key_id: Optional[int],
    user_id: Optional[int],
    node_id: int,
    model_name: str,
    req_preview: str,
    client_ip: str,
) -> AsyncIterator[bytes]:
    t0 = time.perf_counter()
    url = tunnel_url.rstrip("/") + "/v1/chat/completions"
    collected = ""
    status_code = 200
    err_msg = ""
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=10.0)) as client:
            async with client.stream("POST", url, json=body) as resp:
                status_code = resp.status_code
                async for chunk in resp.aiter_bytes():
                    if len(collected) < 1200:
                        collected += chunk.decode("utf-8", errors="ignore")[:400]
                    yield chunk
    except Exception as e:
        status_code = 502
        err_msg = str(e)
        yield f"data: {json.dumps({'error': err_msg})}\n\ndata: [DONE]\n\n".encode("utf-8")
    finally:
        latency = (time.perf_counter() - t0) * 1000.0
        log_gateway_request(
            api_key_id=api_key_id,
            user_id=user_id,
            node_id=node_id,
            endpoint="/v1/chat/completions",
            model_name=model_name,
            status_code=status_code,
            latency_ms=latency,
            request_preview=req_preview,
            response_preview=collected,
            error_message=err_msg,
            client_ip=client_ip,
        )
