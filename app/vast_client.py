"""Lightweight async client for the Vast.ai GPU Cloud API (v0/v1)."""
from __future__ import annotations

import json
import urllib.parse
from typing import Any

import httpx

VAST_API_BASE = "https://console.vast.ai/api"


def _headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key.strip()}",
        "Accept": "application/json",
        "Content-Type": "application/json",
    }


async def get_user_info(api_key: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        r = await client.get(f"{VAST_API_BASE}/v0/users/current/", headers=_headers(api_key))
        r.raise_for_status()
        data = r.json()
    return {
        "id": data.get("id"),
        "email": data.get("email") or "",
        "credit": round(float(data.get("credit") or 0.0), 4),
        "balance": round(float(data.get("balance") or 0.0), 4),
        "balance_threshold": round(float(data.get("balance_threshold") or 0.0), 4),
    }


async def list_instances(api_key: str) -> list[dict[str, Any]]:
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        r = await client.get(f"{VAST_API_BASE}/v1/instances/", headers=_headers(api_key))
        r.raise_for_status()
        data = r.json()
    raw = data.get("instances") if isinstance(data, dict) else []
    out: list[dict[str, Any]] = []
    for inst in raw or []:
        gpu_ram_mb = float(inst.get("gpu_ram") or 0)
        cpu_ram_mb = float(inst.get("cpu_ram") or 0)
        mem_limit_gb = float(inst.get("mem_limit") or 0)
        mem_usage_gb = float(inst.get("mem_usage") or 0) if inst.get("mem_usage") is not None else None
        eff_cores = inst.get("cpu_cores_effective")
        out.append({
            "id": inst.get("id"),
            "label": inst.get("label") or f"vast-{inst.get('id')}",
            "gpu_name": inst.get("gpu_name") or "",
            "num_gpus": int(inst.get("num_gpus") or 1),
            "vram_gb": round(gpu_ram_mb / 1024.0, 1),
            "ram_gb": round(mem_limit_gb, 1) if mem_limit_gb > 0 else round(cpu_ram_mb / 1024.0, 1),
            "mem_usage_gb": round(mem_usage_gb, 2) if mem_usage_gb is not None else None,
            "mem_limit_gb": round(mem_limit_gb, 1) if mem_limit_gb > 0 else None,
            "cpu_cores_effective": int(round(float(eff_cores))) if eff_cores else None,
            "status": inst.get("actual_status") or inst.get("cur_state") or "unknown",
            "status_msg": str(inst.get("status_msg") or "")[:180],
            "dph_total": round(float(inst.get("dph_total") or 0.0), 4),
            "disk_space_gb": round(float(inst.get("disk_space") or 0.0), 1),
            "disk_usage_gb": round(float(inst.get("disk_usage") or 0.0), 1),
            "gpu_util": round(float(inst.get("gpu_util") or 0.0), 1) if inst.get("gpu_util") is not None else None,
            "gpu_temp": round(float(inst.get("gpu_temp") or 0.0), 0) if inst.get("gpu_temp") is not None else None,
            "cpu_util": round(float(inst.get("cpu_util") or 0.0), 1) if inst.get("cpu_util") is not None else None,
            "inet_down_mbps": round(float(inst.get("inet_down") or 0.0), 0),
            "inet_up_mbps": round(float(inst.get("inet_up") or 0.0), 0),
            "duration_s": int(inst.get("duration") or 0),
            "image": inst.get("image_uuid") or "",
            "geolocation": inst.get("geolocation") or "",
            "ssh_host": inst.get("ssh_host") or "",
            "ssh_port": inst.get("ssh_port"),
            "start_date": inst.get("start_date"),
        })
    return out


async def search_offers(
    api_key: str,
    gpu_name: str = "A100 SXM4",
    min_vram_gb: int = 40,
    max_price: float = 2.0,
    limit: int = 10,
    num_gpus: int = 1,
    offer_type: str = "on-demand",
) -> list[dict[str, Any]]:
    q: dict[str, Any] = {
        "verified": {"eq": True},
        "rentable": {"eq": True},
        "num_gpus": {"eq": max(1, int(num_gpus))},
        "dph_total": {"lte": float(max_price)},
        "gpu_ram": {"gte": int(min_vram_gb) * 1000},
        "order": [["dph_total", "asc"]],
        "limit": max(1, min(30, int(limit))),
        "type": offer_type,
    }
    if gpu_name and gpu_name.lower() != "any":
        q["gpu_name"] = {"eq": gpu_name}
    encoded = urllib.parse.quote(json.dumps(q, separators=(",", ":")))
    async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
        r = await client.get(f"{VAST_API_BASE}/v0/bundles/?q={encoded}", headers=_headers(api_key))
        r.raise_for_status()
        data = r.json()
    offers = data.get("offers") if isinstance(data, dict) else []
    out: list[dict[str, Any]] = []
    for o in offers or []:
        out.append({
            "id": o.get("id"),
            "gpu_name": o.get("gpu_name") or "",
            "num_gpus": int(o.get("num_gpus") or 1),
            "vram_gb": round(float(o.get("gpu_ram") or 0) / 1024.0, 0),
            "ram_gb": round(float(o.get("cpu_ram") or 0) / 1024.0, 0),
            "cpu_cores": int(o.get("cpu_cores_effective") or o.get("cpu_cores") or 0),
            "disk_gb": round(float(o.get("disk_space") or 0), 0),
            "dph_total": round(float(o.get("dph_total") or 0.0), 4),
            "reliability": round(float(o.get("reliability2") or 0.0) * 100.0, 1),
            "inet_down_mbps": round(float(o.get("inet_down") or 0.0), 0),
            "inet_up_mbps": round(float(o.get("inet_up") or 0.0), 0),
            "geolocation": o.get("geolocation") or "Unknown",
            "cuda_max": str(o.get("cuda_max_good") or ""),
            "pcie_bw": round(float(o.get("pcie_bw") or 0.0), 1),
        })
    return out


async def create_instance(
    api_key: str,
    offer_id: int,
    label: str,
    disk_gb: int = 80,
    image: str = "pytorch/pytorch:2.5.1-cuda12.4-cudnn9-runtime",
    onstart_cmd: str = "",
    env: dict[str, str] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "client_id": "me",
        "image": image,
        "disk": max(30, int(disk_gb)),
        "label": label[:80],
        "runtype": "ssh",
    }
    if onstart_cmd:
        body["onstart"] = onstart_cmd
    if env:
        body["env"] = env
    async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
        r = await client.put(f"{VAST_API_BASE}/v0/asks/{int(offer_id)}/", headers=_headers(api_key), json=body)
        if r.status_code >= 400:
            raise RuntimeError(f"Vast.ai HTTP {r.status_code}: {r.text[:400]}")
        return r.json()


async def instance_action(api_key: str, instance_id: int, action: str) -> dict[str, Any]:
    iid = int(instance_id)
    async with httpx.AsyncClient(timeout=25.0, follow_redirects=True) as client:
        if action == "destroy":
            r = await client.delete(f"{VAST_API_BASE}/v0/instances/{iid}/", headers=_headers(api_key))
        elif action in ("start", "stop"):
            state = "running" if action == "start" else "stopped"
            r = await client.put(f"{VAST_API_BASE}/v0/instances/{iid}/", headers=_headers(api_key), json={"state": state})
        else:
            raise ValueError(f"Unsupported action: {action}")
        r.raise_for_status()
        try:
            return r.json()
        except Exception:
            return {"success": True, "action": action, "id": iid}
