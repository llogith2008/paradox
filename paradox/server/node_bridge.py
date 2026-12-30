"""Encrypted remote desktop node session manager (pnp/1 over /ws/node)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from paradox.server.node_crypto import (
    MSG_DELTA,
    MSG_JSON,
    PnpProtocolError,
    SessionCipher,
    decode_delta_payload,
)
from paradox.tools.safety_probe import DEFAULT_SAFETY_PROBE, SafetyProbe

logger = logging.getLogger(__name__)

_ACTION_TO_TOOL: dict[str, str] = {
    "run_command": "RUN_COMMAND",
    "exec": "CODE_EXEC",
    "type_text": "TYPE_TEXT",
    "press_key": "PRESS_KEY",
    "write_file": "WRITE_FILE",
    "read_file": "READ_FILE",
    "list_dir": "LIST_DIR",
    "open_app": "OPEN_APP",
    "screenshot": "SCREENSHOT",
    "click": "CLICK_SCREEN",
    "move_mouse": "MOVE_MOUSE",
    "scroll": "SCROLL",
    "clipboard_get": "CLIPBOARD_GET",
    "clipboard_set": "CLIPBOARD_SET",
}

HEARTBEAT_MS = 15_000


def _now_ms() -> int:
    return int(time.time() * 1000)


@dataclass
class NodeSession:
    """State for one authenticated encrypted desktop node connection."""

    device_id: str
    session_id: str
    cipher: SessionCipher
    ws: Any
    metadata: dict[str, Any] = field(default_factory=dict)
    connected_at: float = field(default_factory=time.time)
    last_seen_ms: int = field(default_factory=_now_ms)
    pending: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    last_delta: dict[str, Any] | None = None
    _registered: bool = False
    stats: dict[str, Any] = field(
        default_factory=lambda: {
            "rx_frames": 0,
            "tx_frames": 0,
            "deltas": 0,
            "rpc_calls": 0,
            "rpc_errors": 0,
            "barge_ins": 0,
        }
    )

    def to_public_dict(self) -> dict[str, Any]:
        return {
            "device_id": self.device_id,
            "session_id": self.session_id,
            "metadata": dict(self.metadata),
            "connected_at": self.connected_at,
            "last_seen_ms": self.last_seen_ms,
            "pending_rpcs": len(self.pending),
            "last_delta": dict(self.last_delta) if self.last_delta else None,
            "stats": dict(self.stats),
        }


class NodeBridgeManager:
    """Tracks encrypted pnp/1 sessions, routes RPC calls with SafetyProbe gating, and handles barge-in."""

    def __init__(
        self,
        *,
        safety_probe: SafetyProbe | None = None,
        duplex: Any | None = None,
        hub: Any | None = None,
        auth_store: Any | None = None,
    ) -> None:
        self.safety_probe = safety_probe if safety_probe is not None else DEFAULT_SAFETY_PROBE
        self.duplex = duplex
        self.hub = hub
        self.auth_store = auth_store
        self.default_target: str = "cloud"
        self._sessions: dict[str, NodeSession] = {}

    async def _broadcast(self, event: str, payload: dict[str, Any]) -> None:
        if self.hub is None:
            return
        try:
            await self.hub.broadcast(event, payload)
        except Exception:
            pass

    async def _send_json(self, session: NodeSession, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        packet = session.cipher.encrypt(MSG_JSON, raw)
        await session.ws.send_bytes(packet)
        session.stats["tx_frames"] += 1

    def get_session(self, device_id: str | None = None) -> NodeSession | None:
        target = device_id or self.default_target
        if not target or target == "cloud":
            return None
        return self._sessions.get(target)

    def is_remote_target_active(self) -> bool:
        return self.default_target != "cloud" and self.default_target in self._sessions

    def set_target(self, target: str) -> dict[str, Any]:
        clean = (target or "").strip()
        if not clean:
            raise ValueError("target is required ('cloud' or a paired device_id).")
        if clean == "cloud":
            self.default_target = "cloud"
            return {"ok": True, "default_target": "cloud", "connected": True}
        if clean in self._sessions:
            self.default_target = clean
            return {"ok": True, "default_target": clean, "connected": True}
        if self.auth_store is not None:
            dev = self.auth_store.get_device(clean)
            if dev is not None and not dev.get("revoked"):
                self.default_target = clean
                return {"ok": True, "default_target": clean, "connected": False}
        raise ValueError(f"Unknown or revoked node target: '{clean}'.")

    def register_session(
        self,
        device_id: str,
        session_id: str,
        cipher: SessionCipher,
        ws: Any,
        metadata: dict[str, Any] | None = None,
    ) -> NodeSession:
        prev = self._sessions.get(device_id)
        if prev is not None and prev.session_id != session_id:
            for fut in list(prev.pending.values()):
                if not fut.done():
                    fut.cancel()
            prev.pending.clear()
            if prev.ws is not None and prev.ws is not ws:
                async def _close_replaced(old_ws: Any) -> None:
                    try:
                        await old_ws.close(code=4400, reason="replaced")
                    except TypeError:
                        try:
                            await old_ws.close(code=4400)
                        except Exception:
                            pass
                    except Exception:
                        pass

                try:
                    asyncio.get_running_loop().create_task(_close_replaced(prev.ws))
                except RuntimeError:
                    pass
        session = NodeSession(
            device_id=device_id,
            session_id=session_id,
            cipher=cipher,
            ws=ws,
            metadata=dict(metadata or {}),
        )
        self._sessions[device_id] = session
        return session

    def unregister_session(self, device_id: str, session_id: str | None = None) -> None:
        current = self._sessions.get(device_id)
        if current is None:
            return
        if session_id is not None and current.session_id != session_id:
            return
        self._sessions.pop(device_id, None)
        for fut in list(current.pending.values()):
            if not fut.done():
                fut.cancel()
        current.pending.clear()

    def list_sessions(self) -> list[dict[str, Any]]:
        return [s.to_public_dict() for s in self._sessions.values()]

    async def revoke_disconnect(self, device_id: str) -> bool:
        """Disconnect an active node immediately with close code 4401."""
        session = self._sessions.pop(device_id, None)
        if self.default_target == device_id:
            self.default_target = "cloud"
        if session is None:
            return False
        for fut in list(session.pending.values()):
            if not fut.done():
                fut.cancel()
        session.pending.clear()
        try:
            await session.ws.close(code=4401)
        except Exception:
            pass
        await self._broadcast("node_disconnected", {"device_id": device_id, "reason": "revoked"})
        return True

    async def handle_encrypted_packet(self, session: NodeSession, raw: bytes) -> dict[str, Any] | None:
        """Decrypt and dispatch a single pnp/1 binary frame from a node.

        Raises PnpProtocolError on any framing, direction, replay, or AEAD failure.
        """
        msg_kind, seq, plaintext = session.cipher.decrypt(raw)
        session.last_seen_ms = _now_ms()
        session.stats["rx_frames"] += 1

        if msg_kind == MSG_DELTA:
            meta, image_bytes = decode_delta_payload(plaintext)
            session.stats["deltas"] += 1
            merged = dict(meta)
            merged["rx_seq"] = seq
            merged["bytes"] = len(image_bytes)
            if image_bytes and self.duplex is not None:
                try:
                    dinfo = self.duplex.ingest_frame(image_bytes)
                    merged["duplex"] = dinfo
                except Exception as exc:
                    logger.debug("Duplex frame ingest skipped: %s", exc)
            session.last_delta = merged
            await self._broadcast(
                "node_delta",
                {"device_id": session.device_id, "session_id": session.session_id, "meta": merged},
            )
            return {"type": "frame_delta", "device_id": session.device_id, "meta": merged}

        if msg_kind != MSG_JSON:
            raise PnpProtocolError(f"Unsupported msg_kind: {msg_kind}")

        try:
            msg = json.loads(plaintext.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PnpProtocolError("Malformed decrypted JSON payload.") from exc
        if not isinstance(msg, dict):
            raise PnpProtocolError("Decrypted JSON message must be an object.")

        msg_type = str(msg.get("type") or "")
        if msg_type == "node_register":
            if session._registered:
                raise PnpProtocolError("Duplicate node_register message rejected.")
            clean_meta: dict[str, Any] = {}
            for key, max_len in (("device_name", 120), ("os", 64), ("arch", 32), ("version", 32)):
                if key in msg:
                    val = msg.get(key)
                    if not isinstance(val, str):
                        raise PnpProtocolError(f"Invalid node_register field '{key}': expected string.")
                    clean_meta[key] = val.strip()[:max_len]
            for dim_key in ("screen_width", "screen_height"):
                if dim_key in msg:
                    val = msg.get(dim_key)
                    if isinstance(val, bool) or not isinstance(val, int) or val < 0 or val > 32768:
                        raise PnpProtocolError(f"Invalid node_register field '{dim_key}': expected integer.")
                    clean_meta[dim_key] = val
            if "capabilities" in msg:
                raw_caps = msg.get("capabilities")
                if not isinstance(raw_caps, list) or len(raw_caps) > 64:
                    raise PnpProtocolError("Invalid node_register field 'capabilities': expected list (max 64).")
                clean_caps: list[str] = []
                for item in raw_caps:
                    if not isinstance(item, str):
                        raise PnpProtocolError("Invalid capability entry: expected string.")
                    clean_caps.append(item.strip()[:64])
                clean_meta["capabilities"] = clean_caps
            session.metadata = clean_meta
            session._registered = True
            ready = {
                "type": "node_ready",
                "session_id": session.session_id,
                "heartbeat_ms": HEARTBEAT_MS,
                "safety_mode": "probe_v1",
            }
            await self._send_json(session, ready)
            await self._broadcast(
                "node_connected",
                {"device_id": session.device_id, "session_id": session.session_id, "metadata": dict(session.metadata)},
            )
            return msg

        if msg_type == "rpc_response":
            req_id = str(msg.get("req_id") or "")
            fut = session.pending.pop(req_id, None)
            if fut is not None and not fut.done():
                fut.set_result(msg)
            return msg

        if msg_type == "barge_in":
            reason = str(msg.get("reason") or "node_barge_in")
            session.stats["barge_ins"] += 1
            cancelled = 0
            for req_id in list(session.pending):
                fut = session.pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.cancel()
                    cancelled += 1
            if self.duplex is not None:
                try:
                    await self.duplex.barge_in(reason=f"node:{session.device_id}:{reason}")
                except Exception:
                    pass
            await self._broadcast(
                "node_barge_in",
                {"device_id": session.device_id, "reason": reason, "cancelled_rpcs": cancelled},
            )
            return msg

        if msg_type == "ping":
            pong = {"type": "pong", "timestamp_ms": msg.get("timestamp_ms", _now_ms())}
            await self._send_json(session, pong)
            return msg

        return msg

    async def call_tool(
        self,
        device_id: str | None,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        timeout_s: float = 20.0,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Run SafetyProbe pre-flight, encrypt rpc_request, and await rpc_response."""
        clean_action = (action or "").strip().lower()
        clean_args = dict(args or {})
        mapped_tool = _ACTION_TO_TOOL.get(clean_action, clean_action.upper())

        verdict = self.safety_probe.evaluate(mapped_tool, clean_args, confirmed=confirmed)
        if verdict.action == "block":
            return {
                "ok": False,
                "blocked": True,
                "error": verdict.reason,
                "risk_tier": verdict.risk_tier,
                "rule": verdict.rule,
            }

        target_id = device_id or self.default_target
        if not target_id or target_id == "cloud":
            return {"ok": False, "error": "No remote node target selected (target is 'cloud')."}
        session = self._sessions.get(target_id)
        if session is None:
            return {"ok": False, "error": f"Device '{target_id}' is not connected."}

        requires_approval = verdict.action == "confirm" and not confirmed
        req_id = str(uuid.uuid4())
        deadline_ms = _now_ms() + int(max(0.5, float(timeout_s)) * 1000)

        rpc_req = {
            "type": "rpc_request",
            "req_id": req_id,
            "action": clean_action,
            "args": clean_args,
            "requires_approval": requires_approval,
            "risk_tier": verdict.risk_tier,
            "reason": verdict.reason if requires_approval else "",
            "deadline_ms": deadline_ms,
        }

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        session.pending[req_id] = fut
        session.stats["rpc_calls"] += 1

        try:
            await self._send_json(session, rpc_req)
            resp = await asyncio.wait_for(fut, timeout=timeout_s)
        except asyncio.CancelledError:
            session.pending.pop(req_id, None)
            session.stats["rpc_errors"] += 1
            return {"ok": False, "cancelled": True, "req_id": req_id, "error": "RPC cancelled by barge-in."}
        except asyncio.TimeoutError:
            session.pending.pop(req_id, None)
            session.stats["rpc_errors"] += 1
            return {"ok": False, "timeout": True, "req_id": req_id, "error": f"Node RPC timed out after {timeout_s:g}s."}
        except Exception as exc:
            session.pending.pop(req_id, None)
            session.stats["rpc_errors"] += 1
            return {"ok": False, "req_id": req_id, "error": f"Node transport error: {exc}"}

        out = {
            "ok": bool(resp.get("ok")),
            "req_id": req_id,
            "device_id": session.device_id,
            "data": resp.get("data"),
            "error": resp.get("error"),
            "latency_ms": resp.get("latency_ms"),
            "denied_by_user": bool(resp.get("denied_by_user", False)),
            "risk_tier": verdict.risk_tier,
            "requires_approval": requires_approval,
        }
        if not out["ok"]:
            session.stats["rpc_errors"] += 1
        return out

    async def barge_in(self, device_id: str | None = None, reason: str = "user_interrupt") -> dict[str, Any]:
        """Cancel all matching pending RPC futures immediately and send encrypted barge_in frames."""
        t0 = time.perf_counter()
        if device_id is None:
            targets = list(self._sessions.values())
        else:
            sess = self._sessions.get(device_id)
            targets = [sess] if sess is not None else []

        cancelled_rpcs = 0
        notified: list[str] = []
        frame_payload = {"type": "barge_in", "reason": reason, "timestamp_ms": _now_ms()}

        for sess in targets:
            sess.stats["barge_ins"] += 1
            for req_id in list(sess.pending):
                fut = sess.pending.pop(req_id, None)
                if fut is not None and not fut.done():
                    fut.cancel()
                    cancelled_rpcs += 1

        async def _notify(sess: NodeSession) -> None:
            try:
                await asyncio.wait_for(self._send_json(sess, frame_payload), timeout=0.1)
                notified.append(sess.device_id)
            except Exception:
                pass

        if targets:
            await asyncio.gather(*(_notify(s) for s in targets))

        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        payload = {
            "ok": True,
            "reason": reason,
            "cancelled_rpcs": cancelled_rpcs,
            "notified_devices": notified,
            "latency_ms": latency_ms,
        }
        await self._broadcast("node_barge_in", payload)
        return payload
