import asyncio
import json
import logging
import uuid
from typing import Any, Optional

from fastapi import WebSocket

logger = logging.getLogger("ai_gateway.ws_bridge")


class NodeWSRegistry:
    """In-memory registry of live outbound WebSocket Local LLM Worker connections."""

    def __init__(self) -> None:
        self._sockets: dict[int, WebSocket] = {}
        self._pending: dict[str, tuple[int, asyncio.Future]] = {}

    def is_online(self, node_id: int) -> bool:
        return node_id in self._sockets

    async def register(self, node_id: int, ws: WebSocket) -> None:
        old = self._sockets.get(node_id)
        if old is not None and old is not ws:
            try:
                await old.close(code=4000, reason="Replaced by newer worker connection")
            except Exception:
                pass
        self._sockets[node_id] = ws

    def unregister(self, node_id: int, ws: WebSocket) -> None:
        if self._sockets.get(node_id) is ws:
            self._sockets.pop(node_id, None)
            to_fail = [rid for rid, (nid, _) in self._pending.items() if nid == node_id]
            for rid in to_fail:
                _, fut = self._pending.pop(rid, (None, None))
                if fut and not fut.done():
                    fut.set_exception(ConnectionError("Local LLM Worker ตัดการเชื่อมต่อระหว่างประมวลผล"))

    async def disconnect(self, node_id: int) -> None:
        ws = self._sockets.pop(node_id, None)
        to_fail = [rid for rid, (nid, _) in self._pending.items() if nid == node_id]
        for rid in to_fail:
            _, fut = self._pending.pop(rid, (None, None))
            if fut and not fut.done():
                fut.set_exception(ConnectionError("Node ถูกยกเลิกการเชื่อมต่อ"))
        if ws is not None:
            try:
                await ws.close(code=4001, reason="Node removed or disabled")
            except Exception:
                pass

    def resolve_response(self, msg: dict[str, Any]) -> None:
        req_id = msg.get("req_id")
        if not req_id:
            return
        entry = self._pending.pop(req_id, None)
        if not entry:
            return
        _, fut = entry
        if fut.done():
            return
        if msg.get("ok"):
            fut.set_result(msg.get("data"))
        else:
            fut.set_exception(RuntimeError(str(msg.get("error") or "Worker returned an error")))

    async def call(
        self,
        node_id: int,
        action: str,
        payload: Optional[dict[str, Any]] = None,
        timeout: float = 120.0,
    ) -> Any:
        ws = self._sockets.get(node_id)
        if ws is None:
            raise ConnectionError("Local LLM Worker ไม่ได้เชื่อมต่อผ่าน WebSocket (Offline)")

        req_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        fut: asyncio.Future = loop.create_future()
        self._pending[req_id] = (node_id, fut)
        try:
            await ws.send_text(
                json.dumps(
                    {
                        "type": "request",
                        "req_id": req_id,
                        "action": action,
                        "payload": payload or {},
                    },
                    ensure_ascii=False,
                )
            )
            return await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            raise TimeoutError(f"Local LLM Worker ไม่ตอบกลับภายใน {int(timeout)} วินาที")
        finally:
            self._pending.pop(req_id, None)


node_ws_registry = NodeWSRegistry()
