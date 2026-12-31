"""FastAPI application serving the PARADOX Phase 1 API, WebSocket, and HUD UI."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import logging
import os
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from paradox.ai.base import ProviderError
from paradox.ai.router import ModelRouter
from paradox.apps import (
    control_media,
    inspect_app_ui,
    list_desktop_windows,
    list_installed_cli_anything,
    list_media_players,
    search_cli_hub,
)
from paradox.apps.cli_anything import find_cli_hub
from paradox.config import (
    BLENDER_DIR,
    CALENDAR_ICS_PATH,
    CAMERA_DIR,
    DB_PATH,
    ENV_PATH,
    PHONE_DIR,
    PLUGINS_DIR,
    SCREENSHOTS_DIR,
    SETTINGS_PATH,
    WHATSAPP_PROFILE_DIR,
    ParadoxSettings,
    get_api_keys,
    get_api_token,
    load_settings,
    mask_secret,
    save_settings,
    update_env_vars,
)
from paradox.mcp import MCPClientManager
from paradox.mcp.client import MCP_CONFIG_PATH
from paradox.desktop import get_lan_companion_info, launch_circle_overlay, launch_tray_dock
from paradox.memory.context import ConversationManager
from paradox.memory.store import MemoryStore, SensitiveDataError
from paradox.ai.flashcua_adapter import FlashCUAWorker
from paradox.orchestrator import MultiAgentOrchestrator
from paradox.planner.engine import TaskPlanner
from paradox.runtime import DuplexRuntime
from paradox.server.auth import AuthStore
from paradox.server.node_bridge import NodeBridgeManager
from paradox.server.routers import (
    build_auth_router,
    build_duplex_router,
    build_evals_router,
    build_flashcua_router,
    build_node_router,
    build_orchestrator_router,
    build_pc_gateway_router,
    build_vision_stream_router,
)
from paradox.tools.safety_probe import SafetyProbe
from paradox.vision.grounding import HybridGrounder
from paradox.vision.specialist_grounder import SpecialistGrounder
from paradox.system.reminders import pop_due_reminders
from paradox.system.routines import check_emergency_watch_sync, check_system_alerts, pop_due_routines, run_cognitive_heartbeat_sync
from paradox.system.telemetry import collect_telemetry, format_telemetry_summary, get_cached_telemetry, is_online
from paradox.tools import AppDiscovery, WebSessionState, build_default_registry
from paradox.tools.calendar_tools import get_all_events, get_upcoming_calendar_alerts_sync
from paradox.tools.email_tools import _get_email_config, _verify_email_connection_sync
from paradox.tools.file_tools import _resolve_safe_path
from paradox.tools.self_tools import infer_mail_hosts, normalize_app_password
from paradox.vision import CameraManager, LinuxInputController, ScreenCaptureManager
from paradox.voice.manager import VoiceStateManager, is_stop_phrase
from paradox.voice.stt import OfflineSTTEngine
from paradox.voice.tts import TTSEngine
from paradox.whatsapp import WhatsAppBridge

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


def mp3_to_wav_16k(mp3_bytes: bytes) -> bytes:
    """Transcode in-memory MP3 audio bytes to 16 kHz mono 16-bit PCM WAV using PyAV."""
    if not mp3_bytes:
        return b""
    import io
    import wave
    import av

    pcm_chunks: list[bytes] = []
    with av.open(io.BytesIO(mp3_bytes), mode="r") as container:
        audio_stream = next((s for s in container.streams if s.type == "audio"), None)
        if audio_stream is None:
            raise ValueError("Input audio contains no audio stream.")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
        for frame in container.decode(audio_stream):
            for resampled in resampler.resample(frame):
                pcm_chunks.append(resampled.to_ndarray().tobytes())
        for resampled in resampler.resample(None):
            pcm_chunks.append(resampled.to_ndarray().tobytes())

    out_buf = io.BytesIO()
    with wave.open(out_buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"".join(pcm_chunks))
    return out_buf.getvalue()


class ChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=6000)
    source: str = Field(default="text")


class ModelSelectRequest(BaseModel):
    provider: str
    model: str
    target: str = Field(default="primary")  # "primary" | "fallback"


class SettingsUpdateRequest(BaseModel):
    temperature: float | None = Field(default=None, ge=0.0, le=1.5)
    response_verbosity: str | None = None
    personality: str | None = None
    ui_theme: str | None = None
    voice: dict[str, Any] | None = None


class TTSRequest(BaseModel):
    text: str = Field(..., min_length=1, max_length=4000)
    language: str = Field(default="english")
    voice_override: str | None = None
    rate_override: float | None = Field(default=None, ge=0.6, le=1.8)


class MemoryCreateRequest(BaseModel):
    category: str = Field(default="user_info", min_length=1, max_length=60)
    key: str = Field(..., min_length=1, max_length=120)
    value: str = Field(..., min_length=1, max_length=1000)


class MemoryUpdateRequest(BaseModel):
    value: str = Field(..., min_length=1, max_length=1000)
    key: str | None = None
    category: str | None = None


class TaskConfirmRequest(BaseModel):
    approved: bool


class ReminderCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=250)
    due_at: str = Field(default="today", min_length=1, max_length=120)


class FrameUploadRequest(BaseModel):
    image_base64: str = Field(..., min_length=16)
    question: str | None = None


class CircleSearchRequest(BaseModel):
    x: int = Field(..., ge=0)
    y: int = Field(..., ge=0)
    width: int = Field(..., ge=8)
    height: int = Field(..., ge=8)
    action: str = Field(default="ask", max_length=32)
    prompt: str = Field(default="", max_length=500)
    screenshot_path: str = Field(default="", max_length=500)


class EmailConfigRequest(BaseModel):
    email_address: str = Field(..., min_length=3, max_length=254)
    app_password: str = Field(default="", max_length=200)
    imap_host: str = Field(default="", max_length=120)
    smtp_host: str = Field(default="", max_length=120)
    verify_connection: bool = True


class MacroCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    steps: list[dict[str, Any]] = Field(..., min_length=1, max_length=12)
    description: str = Field(default="", max_length=240)


class MediaControlRequest(BaseModel):
    action: str = Field(default="status", max_length=30)
    player: str = Field(default="", max_length=120)


class ConnectionHub:
    """Broadcasts live state and telemetry updates to connected HUD clients."""

    def __init__(self) -> None:
        self._sockets: set[WebSocket] = set()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        self._sockets.add(ws)

    def disconnect(self, ws: WebSocket) -> None:
        self._sockets.discard(ws)

    async def broadcast(self, event: str, payload: dict[str, Any]) -> None:
        if not self._sockets:
            return
        dead: list[WebSocket] = []
        message = {"event": event, "data": payload}
        for ws in list(self._sockets):
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self._sockets.discard(ws)


def create_app(
    *,
    db_path: Path = DB_PATH,
    settings_path: Path = SETTINGS_PATH,
    env_path: Path = ENV_PATH,
    plugins_dir: Path = PLUGINS_DIR,
    blender_dir: Path = BLENDER_DIR,
    calendar_ics_path: Path = CALENDAR_ICS_PATH,
    screenshots_dir: Path = SCREENSHOTS_DIR,
    camera_dir: Path = CAMERA_DIR,
    phone_dir: Path = PHONE_DIR,
    whatsapp_profile_dir: Path = WHATSAPP_PROFILE_DIR,
    mcp_config_path: Path = MCP_CONFIG_PATH,
    wa_bridge: WhatsAppBridge | None = None,
    enable_telemetry_loop: bool = True,
) -> FastAPI:
    """Create and configure the PARADOX FastAPI application."""
    settings: ParadoxSettings = load_settings(settings_path)
    store = MemoryStore(db_path=db_path)
    router = ModelRouter(settings=settings)
    screen_mgr = ScreenCaptureManager(output_dir=screenshots_dir)
    input_ctrl = LinuxInputController()
    camera_mgr = CameraManager(output_dir=camera_dir)
    web_state = WebSessionState()
    wa_bridge = wa_bridge if wa_bridge is not None else WhatsAppBridge(profile_dir=whatsapp_profile_dir)
    hub = ConnectionHub()
    offline_stt = OfflineSTTEngine()
    auth_store = AuthStore(db_path=db_path, data_dir=db_path.parent)
    node_bridge = NodeBridgeManager(safety_probe=SafetyProbe(), hub=hub, auth_store=auth_store)

    def _on_camera_state(active: bool) -> None:
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(hub.broadcast("camera_indicator", {"active": active}))
        except RuntimeError:
            pass

    registry = build_default_registry(
        store,
        router=router,
        settings=settings,
        settings_path=settings_path,
        env_path=env_path,
        plugins_dir=plugins_dir,
        blender_dir=blender_dir,
        calendar_ics_path=calendar_ics_path,
        screenshots_dir=screenshots_dir,
        offline_stt=offline_stt,
        on_settings_updated=lambda payload: hub.broadcast("settings_updated", payload),
        screen_mgr=screen_mgr,
        input_ctrl=input_ctrl,
        camera_mgr=camera_mgr,
        on_camera_state=_on_camera_state,
        web_state=web_state,
        wa_bridge=wa_bridge,
        on_agent_event=hub.broadcast,
        node_bridge=node_bridge,
    )
    orchestrator = MultiAgentOrchestrator(registry=registry, router=router)
    from paradox.tools.agent_tools import register_agent_tools
    register_agent_tools(registry, router=router, orchestrator=orchestrator, on_event=hub.broadcast)
    planner = TaskPlanner(registry=registry, router=router)
    convo = ConversationManager(
        store=store,
        router=router,
        settings=settings,
        planner=planner,
        web_state=web_state,
    )
    tts = TTSEngine()
    voice_state = VoiceStateManager()
    mcp_mgr = MCPClientManager(config_path=mcp_config_path)

    async def _atspi_ground_lookup(app_name: str, target: str) -> dict[str, Any] | None:
        from paradox.apps import inspect_app_ui

        res = await inspect_app_ui(app_query=app_name, max_nodes=60)
        if not res.get("ok"):
            return None
        q_low = (target or "").strip().lower()
        for el in res.get("elements") or []:
            nm = str(el.get("name") or "").strip()
            if nm and (q_low == nm.lower() or q_low in nm.lower()):
                bbox = el.get("bbox")
                if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                    l, t, r, b = (int(v) for v in bbox)
                    return {"found": True, "x": (l + r) // 2, "y": (t + b) // 2, "bbox": [l, t, r, b], "label": nm}
        return None

    flashcua_worker = FlashCUAWorker()
    specialist_grounder = SpecialistGrounder()

    async def _vlm_ground_lookup(target: str, image_bytes: bytes) -> dict[str, Any] | None:
        if specialist_grounder.is_configured():
            sp_hit = await specialist_grounder.locate(target, image_bytes)
            if sp_hit and sp_hit.get("found"):
                return sp_hit
        if node_bridge.should_use_laptop() and image_bytes:
            import io as _io
            import re as _re
            from PIL import Image as _Image
            try:
                with _Image.open(_io.BytesIO(image_bytes)) as _im:
                    lw, lh = _im.size
                    fmt = (_im.format or "JPEG").lower()
                mime = "image/png" if fmt == "png" else "image/jpeg"
                prompt = (
                    f"Locate the UI element described as: '{target}' on this {lw}x{lh} laptop screenshot. "
                    'Return ONLY JSON: {"found": true/false, "confidence": 0.0-1.0, "x_norm": 0-1000, "y_norm": 0-1000}.'
                )
                resp = await router.analyze_image(prompt=prompt, image_bytes=image_bytes, mime_type=mime)
                m = _re.search(r"\{[\s\S]*\}", resp.text or "")
                if m:
                    parsed = json.loads(m.group(0))
                    if parsed.get("found") and float(parsed.get("confidence", 0.0)) >= 0.65:
                        lx = max(0, min(lw - 1, round((float(parsed["x_norm"]) / 1000.0) * lw)))
                        ly = max(0, min(lh - 1, round((float(parsed["y_norm"]) / 1000.0) * lh)))
                        return {"found": True, "x": lx, "y": ly, "label": target}
            except Exception:
                pass
            return None
        from paradox.vision.screen import VisionScreenAnalyzer

        analyzer = VisionScreenAnalyzer(capture=screen_mgr, router=router)
        ident = await analyzer.identify_ui_target(target)
        if ident.get("found"):
            return {"found": True, "x": int(ident["x"]), "y": int(ident["y"]), "label": target}
        return None

    def _runtime_system_summary(tel: dict[str, Any]) -> str:
        if node_bridge.should_use_laptop():
            return node_bridge.active_laptop_summary()
        return format_telemetry_summary(tel)

    grounder = HybridGrounder(atspi_lookup=_atspi_ground_lookup, vlm_lookup=_vlm_ground_lookup)
    duplex = DuplexRuntime(delta_stream=screen_mgr.delta_stream, on_event=hub.broadcast)
    node_bridge.duplex = duplex
    _stt_breaker: dict[str, float] = {"gemini_skip_until": 0.0}

    async def _handle_node_audio(session: Any, meta: dict[str, Any], audio_bytes: bytes) -> None:
        try:
            stt_lang = str(meta.get("lang") or meta.get("language") or settings.voice.stt_lang or "en-IN")
            raw_fmt = str(meta.get("format") or "wav").strip().lower().lstrip(".")
            suffix = f".{raw_fmt}" if raw_fmt in {"wav", "mp3", "webm", "ogg", "m4a", "flac"} else ".wav"
            # Fast energy gate: avoid sending pure silence/fan noise to Gemini STT (prevents hallucinations & API cost).
            if raw_fmt == "wav":
                try:
                    import io as _io
                    import math as _math
                    import wave as _wave
                    import numpy as _np

                    with _wave.open(_io.BytesIO(audio_bytes), "rb") as _wf:
                        if _wf.getsampwidth() == 2 and _wf.getnchannels() == 1:
                            _pcm = _np.frombuffer(_wf.readframes(_wf.getnframes()), dtype=_np.int16).astype(_np.float32) / 32768.0
                            if _pcm.size > 0:
                                _rms = float(_np.sqrt(_np.mean(_pcm * _pcm)))
                                _dbfs = -120.0 if _rms <= 1e-7 else 20.0 * _math.log10(_rms)
                                if _dbfs < -45.0:
                                    await node_bridge.send_json_message(
                                        {"type": "voice_transcript", "text": "", "language": stt_lang, "stopped": False},
                                        device_id=session.device_id,
                                    )
                                    return
                except Exception:
                    pass
            mime_map = {
                "wav": "audio/wav",
                "mp3": "audio/mp3",
                "webm": "audio/webm",
                "ogg": "audio/ogg",
                "m4a": "audio/mp4",
                "flac": "audio/flac",
            }
            stt_res: dict[str, Any] | None = None
            gemini_prov = router.providers.get("gemini") if hasattr(router, "providers") else None
            gemini_stt_ok = time.monotonic() >= _stt_breaker["gemini_skip_until"]
            if (
                gemini_stt_ok
                and gemini_prov is not None
                and gemini_prov.is_configured()
                and hasattr(gemini_prov, "transcribe_audio")
            ):
                try:
                    stt_model = (
                        settings.primary_model
                        if settings.primary_provider == "gemini" and settings.primary_model
                        else "gemini-3.1-flash-lite"
                    )
                    g_resp = await gemini_prov.transcribe_audio(
                        model=stt_model,
                        audio_bytes=audio_bytes,
                        mime_type=mime_map.get(raw_fmt, "audio/wav"),
                        language_hint=stt_lang,
                        timeout_sec=8.0,
                    )
                    stt_res = {
                        "ok": True,
                        "text": g_resp.text,
                        "language": stt_lang.split("-")[0] or "en",
                        "model": f"gemini/{g_resp.model}",
                        "latency_ms": g_resp.latency_ms,
                    }
                except Exception as exc:
                    err_l = str(exc).lower()
                    if any(tok in err_l for tok in ("503", "unavailable", "timed out", "timeout", "429")):
                        # Circuit-breaker: stop paying a multi-second Gemini timeout on every utterance.
                        _stt_breaker["gemini_skip_until"] = time.monotonic() + 60.0
                    logger.warning("Gemini native audio STT failed (falling back to faster-whisper): %s", exc)
            if stt_res is None:
                stt_res = await asyncio.to_thread(
                    offline_stt.transcribe_bytes,
                    audio_bytes,
                    stt_lang=stt_lang,
                    suffix=suffix,
                )
            if not stt_res.get("ok"):
                err_msg = str(stt_res.get("error") or "Speech transcription failed.")
                logger.warning("Node voice STT failed for device %s: %s", session.device_id, err_msg)
                await node_bridge.send_json_message(
                    {"type": "error", "code": "stt_failed", "message": err_msg[:200]},
                    device_id=session.device_id,
                )
                return
            text = str(stt_res.get("text") or "").strip()
            lang = str(stt_res.get("language") or stt_lang)
            stopped = bool(text and is_stop_phrase(text))
            await node_bridge.send_json_message(
                {"type": "voice_transcript", "text": text, "language": lang, "stopped": stopped},
                device_id=session.device_id,
            )
            if not text:
                return
            if stopped:
                tts.stop_offline()
                voice_state.set_state("idle")
                await hub.broadcast("state", {"state": "idle"})
                await node_bridge.barge_in(session.device_id, reason="voice_stop")
                return

            voice_state.set_state("thinking")
            await hub.broadcast("state", {"state": "thinking"})
            tel = await asyncio.to_thread(get_cached_telemetry)
            turn = await convo.process_turn(
                text,
                source="voice",
                system_summary=_runtime_system_summary(tel),
                on_event=hub.broadcast,
            )
            assistant_msg = turn.get("assistant_message") or {}
            reply_text = str(assistant_msg.get("content") or "").strip()
            reply_lang = str(turn.get("language") or assistant_msg.get("language") or "english")
            await node_bridge.send_json_message(
                {"type": "chat_reply", "text": reply_text, "language": reply_lang},
                device_id=session.device_id,
            )
            if reply_text and settings.voice.enabled:
                try:
                    mp3_bytes = await tts.synthesize_mp3(
                        reply_text,
                        language=reply_lang,
                        voice_settings=settings.voice,
                    )
                    if mp3_bytes:
                        wav_bytes = await asyncio.to_thread(mp3_to_wav_16k, mp3_bytes)
                        if wav_bytes:
                            await node_bridge.send_audio(
                                wav_bytes,
                                {
                                    "format": "wav",
                                    "sample_rate": 16000,
                                    "channels": 1,
                                    "text": reply_text[:500],
                                    "lang": reply_lang,
                                    "language": reply_lang,
                                },
                                device_id=session.device_id,
                            )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("Node voice reply TTS/audio failed: %s", exc)
        except asyncio.CancelledError:
            logger.debug("Node audio task cancelled for device %s", session.device_id)
            raise
        finally:
            voice_state.set_state("idle")
            try:
                await hub.broadcast("state", {"state": "idle"})
            except Exception:
                pass

    node_bridge.audio_handler = _handle_node_audio

    async def _on_duplex_interrupt(_reason: str) -> None:
        tts.stop_offline()
        voice_state.set_state("idle")
        for run_id, run in list(getattr(orchestrator, "_runs", {}).items()):
            if getattr(run, "status", "") == "running":
                orchestrator.cancel(run_id)
        if not str(_reason).startswith("node:"):
            await node_bridge.barge_in(reason=_reason)
        await hub.broadcast("state", {"state": "idle"})

    duplex.register_interrupt_hook(_on_duplex_interrupt)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        telemetry_task: asyncio.Task[None] | None = None
        reminder_task: asyncio.Task[None] | None = None
        try:
            await mcp_mgr.connect_all(registry)
        except Exception:
            pass
        if enable_telemetry_loop:
            async def _telemetry_ticker() -> None:
                while True:
                    try:
                        tel = await asyncio.to_thread(collect_telemetry)
                        await hub.broadcast("telemetry", tel)
                    except asyncio.CancelledError:
                        break
                    except Exception:
                        pass
                    await asyncio.sleep(3.0)

            _wa_last_check = 0.0
            _wa_seen_chats: dict[str, str] = {}

            async def _reminder_ticker() -> None:
                nonlocal _wa_last_check, _wa_seen_chats
                while True:
                    try:
                        due = await asyncio.to_thread(pop_due_reminders, store)
                        for rem in due:
                            await hub.broadcast("reminder_due", rem)
                        due_routines = await asyncio.to_thread(pop_due_routines, store)
                        for rt in due_routines:
                            await hub.broadcast("routine_alert", rt)
                            if rt.get("task_prompt"):
                                try:
                                    tel_rt = await asyncio.to_thread(get_cached_telemetry)
                                    await convo.process_turn(
                                        str(rt["task_prompt"]),
                                        source="routine",
                                        system_summary=_runtime_system_summary(tel_rt),
                                        on_event=hub.broadcast,
                                    )
                                except Exception:
                                    pass
                        cal_alerts = await asyncio.to_thread(get_upcoming_calendar_alerts_sync, calendar_ics_path)
                        for ev in cal_alerts:
                            await hub.broadcast("system_alert", {"kind": "calendar", "title": "Upcoming Event", "message": f"Starting soon: {ev['title']}"})
                        sys_alerts = await asyncio.to_thread(check_system_alerts)
                        for sa in sys_alerts:
                            await hub.broadcast("system_alert", sa)
                        em_alerts = await asyncio.to_thread(check_emergency_watch_sync)
                        for ea in em_alerts:
                            await hub.broadcast("system_alert", ea)
                        hb = await asyncio.to_thread(run_cognitive_heartbeat_sync, store)
                        if hb is not None:
                            await hub.broadcast("cognitive_heartbeat", hb)

                        # Periodic WhatsApp background monitor
                        _pref_map = {m["key"]: m["value"] for m in store.list_memories(category="preferences")}
                        if _pref_map.get("wa_monitor_enabled") == "true":
                            try:
                                interval_min = max(1, int(_pref_map.get("wa_monitor_interval_min") or "5"))
                            except ValueError:
                                interval_min = 5
                            now_ts = time.time()
                            if (now_ts - _wa_last_check) >= interval_min * 60:
                                _wa_last_check = now_ts
                                try:
                                    st = await wa_bridge.get_status(connect_if_needed=False)
                                    if st.get("connected"):
                                        res = await wa_bridge.read_chat(contact="", limit=8)
                                        chats = (res or {}).get("chats") or []
                                        if not _wa_seen_chats:
                                            for ch in chats:
                                                cname = str(ch.get("name") or ch.get("contact") or "")
                                                cprev = str(ch.get("last_message") or ch.get("preview") or "")
                                                if cname:
                                                    _wa_seen_chats[cname] = cprev
                                        else:
                                            for ch in chats:
                                                cname = str(ch.get("name") or ch.get("contact") or "")
                                                cprev = str(ch.get("last_message") or ch.get("preview") or "")
                                                if cname and cprev and _wa_seen_chats.get(cname) != cprev:
                                                    _wa_seen_chats[cname] = cprev
                                                    await hub.broadcast(
                                                        "system_alert",
                                                        {"kind": "whatsapp", "title": f"WhatsApp: {cname}", "message": cprev[:180]},
                                                    )
                                                    subprocess.Popen(
                                                        ["notify-send", f"PARADOX WhatsApp: {cname}", cprev[:180]],
                                                        stdout=subprocess.DEVNULL,
                                                        stderr=subprocess.DEVNULL,
                                                    )
                                except Exception:
                                    pass
                    except asyncio.CancelledError:
                        break
                    except Exception:
                        pass
                    await asyncio.sleep(10.0)

            telemetry_task = asyncio.create_task(_telemetry_ticker())
            reminder_task = asyncio.create_task(_reminder_ticker())
        try:
            yield
        finally:
            if telemetry_task is not None:
                telemetry_task.cancel()
            if reminder_task is not None:
                reminder_task.cancel()
            await duplex.stop()
            await flashcua_worker.aclose()
            await mcp_mgr.close_all()
            input_ctrl.close()
            await wa_bridge.close()
            await router.aclose()

    app = FastAPI(title="PARADOX Linux Assistant", version="2.0.0", lifespan=lifespan)
    app.include_router(build_auth_router(auth_store, node_bridge=node_bridge))
    app.include_router(build_orchestrator_router(orchestrator, hub))
    app.include_router(build_vision_stream_router(screen_mgr, hub))
    app.include_router(build_evals_router(router, env_path, calendar_ics_path))
    app.include_router(build_flashcua_router(flashcua_worker, specialist_grounder, screen_mgr))

    _PUBLIC_PATHS = frozenset({
        "/api/health",
        "/api/auth/server-key",
        "/api/auth/login",
        "/api/auth/refresh",
        "/api/auth/bootstrap",
    })

    def _is_strict_auth_path(path: str) -> bool:
        return (
            path == "/api/auth/logout"
            or path == "/api/auth/audit"
            or path.startswith("/api/auth/totp/")
            or path == "/api/devices"
            or path.startswith("/api/devices/")
            or path == "/api/nodes"
            or path.startswith("/api/nodes/")
            or path == "/api/pc"
            or path.startswith("/api/pc/")
        )

    def _is_loopback_client(client_host: str | None) -> bool:
        if client_host in {"127.0.0.1", "::1", "localhost"}:
            return True
        return client_host == "testclient" and bool(os.environ.get("PYTEST_CURRENT_TEST"))

    def _is_https_conn(request: Request) -> bool:
        if request.url.scheme.lower() == "https":
            return True
        forwarded_proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
        return forwarded_proto == "https"

    def _is_authorized_request(
        headers: Any,
        query_params: Any,
        cookies: Any,
        client_host: str | None,
        *,
        path: str = "",
    ) -> tuple[bool, bool]:
        """Return (ok, set_cookie_from_query)."""
        # 1. Valid p1.* Ed25519 access token (Bearer or paradox_access cookie)
        auth_hdr = str(headers.get("authorization") or "")
        bearer_cand = auth_hdr[7:].strip() if auth_hdr.lower().startswith("bearer ") else ""
        if bearer_cand.startswith("p1.") and auth_store.verify_access_token(bearer_cand) is not None:
            return True, False
        access_cookie = str(cookies.get("paradox_access") or "").strip()
        if access_cookie.startswith("p1.") and auth_store.verify_access_token(access_cookie) is not None:
            return True, False

        # 2. Existing PARADOX_API_TOKEN (if configured)
        token = get_api_token()
        if token:
            if bearer_cand and hmac.compare_digest(bearer_cand, token):
                return True, False
            q_tok = str(query_params.get("token") or "").strip()
            if q_tok and hmac.compare_digest(q_tok, token):
                return True, True
            c_tok = str(cookies.get("paradox_token") or "").strip()
            if c_tok and hmac.compare_digest(c_tok, token):
                return True, False

        # 3. Strict paths forbid silent localhost bypass once owner_account is bootstrapped or API token is set
        bootstrapped = auth_store.is_bootstrapped()
        if (bootstrapped or token) and _is_strict_auth_path(path):
            return False, False

        is_local = _is_loopback_client(client_host)
        # 4. Unbootstrapped mode without API token: loopback-only unless PARADOX_ALLOW_REMOTE_UNAUTH=1
        if not token and not bootstrapped:
            if is_local or os.environ.get("PARADOX_ALLOW_REMOTE_UNAUTH", "0").strip() == "1":
                return True, False
            return False, False
        # 5. Once bootstrapped, default PARADOX_AUTH_ALLOW_LOCALHOST to "0" unless explicitly set to "1"
        default_allow_local = "0" if bootstrapped else "1"
        allow_local = os.environ.get("PARADOX_AUTH_ALLOW_LOCALHOST", default_allow_local).strip() == "1"
        if allow_local and is_local:
            return True, False
        return False, False

    app.include_router(
        build_node_router(
            auth_store,
            node_bridge=node_bridge,
            is_authorized_fn=_is_authorized_request,
        )
    )
    app.include_router(
        build_pc_gateway_router(
            auth_store,
            node_bridge=node_bridge,
            is_authorized_fn=_is_authorized_request,
        )
    )
    app.include_router(build_duplex_router(duplex, screen_mgr, grounder, hub, is_authorized_fn=_is_authorized_request))

    @app.middleware("http")
    async def auth_middleware(request: Request, call_next):
        path = request.url.path
        if path in _PUBLIC_PATHS or path.startswith("/static/"):
            return await call_next(request)
        client_host = request.client.host if request.client else None
        ok, from_query = _is_authorized_request(
            request.headers,
            request.query_params,
            request.cookies,
            client_host,
            path=path,
        )
        if not ok:
            return JSONResponse(status_code=401, content={"detail": "Unauthorized: valid session or API token required."})
        resp = await call_next(request)
        if from_query and get_api_token():
            resp.set_cookie(
                "paradox_token",
                get_api_token(),
                httponly=True,
                samesite="lax",
                secure=_is_https_conn(request),
            )
        return resp
    app.state.paradox = {
        "settings": settings,
        "settings_path": settings_path,
        "store": store,
        "auth_store": auth_store,
        "node_bridge": node_bridge,
        "router": router,
        "registry": registry,
        "planner": planner,
        "convo": convo,
        "tts": tts,
        "offline_stt": offline_stt,
        "voice_state": voice_state,
        "hub": hub,
        "screen_mgr": screen_mgr,
        "input_ctrl": input_ctrl,
        "camera_mgr": camera_mgr,
        "web_state": web_state,
        "wa_bridge": wa_bridge,
        "orchestrator": orchestrator,
        "duplex": duplex,
        "grounder": grounder,
        "flashcua_worker": flashcua_worker,
        "specialist_grounder": specialist_grounder,
    }

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "index.html",
            headers={"Cache-Control": "no-store, must-revalidate"},
        )

    @app.get("/aim-trainer", include_in_schema=False)
    async def aim_trainer_page() -> FileResponse:
        return FileResponse(
            STATIC_DIR / "aim_trainer.html",
            headers={"Cache-Control": "no-store, must-revalidate"},
        )

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        tel = await asyncio.to_thread(collect_telemetry)
        return {
            "status": "online",
            "phase": "8.0",
            "tools_count": len(registry.list_tools()),
            "state": voice_state.state,
            "screen_share": screen_mgr.has_fresh_hud_frame(),
            "camera_active": camera_mgr.is_active,
            "primary_provider": settings.primary_provider,
            "primary_model": settings.primary_model,
            "fallback_provider": settings.fallback_provider,
            "fallback_model": settings.fallback_model,
            "vision_fast_provider": settings.vision_provider,
            "vision_fast_model": settings.vision_model,
            "vision_expert_provider": settings.vision_expert_provider,
            "vision_expert_model": settings.vision_expert_model,
            "online": tel["online"],
        }

    @app.get("/api/telemetry")
    async def telemetry() -> dict[str, Any]:
        return await asyncio.to_thread(collect_telemetry)

    @app.get("/api/models")
    async def list_models(live: bool = False) -> dict[str, Any]:
        providers = await router.check_providers() if live else {
            name: {"configured": prov.is_configured(), "healthy": None, "detail": "Not probed"}
            for name, prov in router.providers.items()
        }
        models = router.catalog()
        if live:
            models = sorted(
                models,
                key=lambda m: (
                    not bool((providers.get(m["provider"]) or {}).get("healthy")),
                    not bool((providers.get(m["provider"]) or {}).get("configured")),
                ),
            )
        return {
            "primary": {"provider": settings.primary_provider, "model": settings.primary_model},
            "fallback": {"provider": settings.fallback_provider, "model": settings.fallback_model},
            "providers": providers,
            "models": models,
        }

    @app.post("/api/models/select")
    async def select_model(req: ModelSelectRequest) -> dict[str, Any]:
        try:
            if req.target == "fallback":
                router.select_fallback(req.provider, req.model)
            else:
                router.select_primary(req.provider, req.model)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        save_settings(settings, settings_path)
        await hub.broadcast("settings_updated", {"primary_provider": settings.primary_provider, "primary_model": settings.primary_model})
        return {
            "ok": True,
            "primary": {"provider": settings.primary_provider, "model": settings.primary_model},
            "fallback": {"provider": settings.fallback_provider, "model": settings.fallback_model},
        }

    @app.get("/api/settings")
    async def get_settings_endpoint() -> dict[str, Any]:
        from dataclasses import asdict
        return asdict(settings)

    @app.put("/api/settings")
    async def update_settings_endpoint(req: SettingsUpdateRequest) -> dict[str, Any]:
        from dataclasses import asdict
        if req.temperature is not None:
            settings.temperature = req.temperature
        if req.response_verbosity in {"concise", "adaptive", "detailed"}:
            settings.response_verbosity = req.response_verbosity
        if req.personality in {"friend", "professional", "coach", "creative", "nerd", "concise"}:
            settings.personality = req.personality
        if req.ui_theme in {"dark", "midnight", "emerald", "amber", "crimson", "cyberpunk", "frost", "slate"}:
            settings.ui_theme = req.ui_theme
        if req.voice:
            for k, v in req.voice.items():
                if hasattr(settings.voice, k):
                    setattr(settings.voice, k, v)
        save_settings(settings, settings_path)
        payload = asdict(settings)
        await hub.broadcast("settings_updated", payload)
        return payload

    @app.get("/api/config/integrations")
    async def get_integrations_config() -> dict[str, Any]:
        email_cfg = _get_email_config()
        keys = get_api_keys()
        return {
            "email": {
                "address": email_cfg["address"],
                "imap_host": email_cfg["imap_host"],
                "smtp_host": email_cfg["smtp_host"],
                "password_configured": bool(email_cfg["password"]),
                "password_masked": mask_secret(email_cfg["password"]),
            },
            "providers": {
                "gemini_configured": bool(keys["gemini"]),
                "gemini_masked": mask_secret(keys["gemini"]),
                "nvidia_configured": bool(keys["nvidia"]),
                "nvidia_masked": mask_secret(keys["nvidia"]),
            },
            "whisper_model": offline_stt.model_size,
        }

    @app.post("/api/config/email")
    async def save_email_config(req: EmailConfigRequest) -> dict[str, Any]:
        import re as _re

        addr = req.email_address.strip()
        if not _re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", addr):
            raise HTTPException(status_code=400, detail=f"Invalid email address: '{addr}'")

        inferred_imap, inferred_smtp = infer_mail_hosts(addr)
        imap_host = req.imap_host.strip() or inferred_imap
        smtp_host = req.smtp_host.strip() or inferred_smtp
        updates: dict[str, str] = {
            "EMAIL_ADDRESS": addr,
            "EMAIL_IMAP_HOST": imap_host,
            "EMAIL_SMTP_HOST": smtp_host,
        }
        clean_pw = normalize_app_password(req.app_password, smtp_host) if req.app_password.strip() else ""
        if clean_pw:
            updates["EMAIL_APP_PASSWORD"] = clean_pw

        updated_keys = await asyncio.to_thread(update_env_vars, updates, env_path)
        try:
            store.upsert_memory("user_info", "email", addr)
        except SensitiveDataError:
            pass

        email_cfg = _get_email_config()
        verified: dict[str, Any] | None = None
        if email_cfg["password"] and req.verify_connection and is_online():
            verified = await asyncio.to_thread(_verify_email_connection_sync)

        await hub.broadcast("settings_updated", {"email_updated": True, "address": addr})
        return {
            "ok": True,
            "updated_keys": updated_keys,
            "email": {
                "address": email_cfg["address"],
                "imap_host": email_cfg["imap_host"],
                "smtp_host": email_cfg["smtp_host"],
                "password_configured": bool(email_cfg["password"]),
                "password_masked": mask_secret(email_cfg["password"]),
            },
            "verified": verified,
        }

    @app.post("/api/config/email/verify")
    async def verify_email_config() -> dict[str, Any]:
        if not is_online():
            return {"ok": False, "error": "System appears offline."}
        return await asyncio.to_thread(_verify_email_connection_sync)

    @app.get("/api/voices")
    async def list_voices() -> dict[str, Any]:
        return {"voices": tts.catalog()}

    @app.post("/api/chat")
    async def chat(req: ChatRequest) -> dict[str, Any]:
        if is_stop_phrase(req.message):
            tts.stop_offline()
            voice_state.set_state("idle")
            await hub.broadcast("state", {"state": "idle"})
            return {
                "stopped": True,
                "assistant_message": {
                    "role": "assistant",
                    "content": "Standing by.",
                    "language": "english",
                },
                "language": "english",
            }

        voice_state.set_state("thinking")
        await hub.broadcast("state", {"state": "thinking"})
        try:
            tel = await asyncio.to_thread(get_cached_telemetry)
            result = await convo.process_turn(
                req.message,
                source=req.source,
                system_summary=_runtime_system_summary(tel),
                on_event=hub.broadcast,
            )
            voice_state.set_state("idle")
            await hub.broadcast("state", {"state": "idle"})
            return result
        except ProviderError as exc:
            voice_state.set_state("idle")
            await hub.broadcast("state", {"state": "idle"})
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except ValueError as exc:
            voice_state.set_state("idle")
            await hub.broadcast("state", {"state": "idle"})
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/chat/upload")
    async def upload_chat_file(file: UploadFile = File(...)) -> dict[str, Any]:
        import re as _re
        import time as _time

        raw_name = Path(file.filename or "upload.txt").name
        safe_name = _re.sub(r"[^a-zA-Z0-9._-]+", "_", raw_name).strip("._") or "upload.bin"
        uploads_dir = Path.home() / "Downloads" / "paradox_uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        dest = uploads_dir / f"{int(_time.time())}_{safe_name}"
        content = await file.read()
        if len(content) > 15 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="File too large (max 15 MB).")
        dest.write_bytes(content)
        is_image = dest.suffix.lower() in {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"}
        is_text = dest.suffix.lower() in {".txt", ".md", ".py", ".js", ".ts", ".html", ".css", ".json", ".csv", ".log"}
        preview = content.decode("utf-8", errors="replace")[:1800] if is_text else ""
        from urllib.parse import quote as _url_quote
        return {
            "ok": True,
            "filename": safe_name,
            "path": str(dest),
            "bytes": len(content),
            "is_image": is_image,
            "is_text": is_text,
            "preview_url": f"/api/docs/view?path={_url_quote(str(dest))}",
            "preview": preview,
        }

    @app.post("/api/chat/stream")
    async def chat_stream(req: ChatRequest) -> StreamingResponse:
        async def _ndjson_gen():
            if is_stop_phrase(req.message):
                tts.stop_offline()
                voice_state.set_state("idle")
                await hub.broadcast("state", {"state": "idle"})
                yield json.dumps({"type": "stopped", "content": "Standing by."}) + "\n"
                return

            voice_state.set_state("thinking")
            asyncio.create_task(hub.broadcast("state", {"state": "thinking"}))
            try:
                tel = await asyncio.to_thread(get_cached_telemetry)
                out_q: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue()
                pending_tts: list[asyncio.Task[None]] = []

                async def _synth_and_push(sentence: str, lang_code: str) -> None:
                    try:
                        mp3 = await tts.synthesize_mp3(
                            sentence,
                            language=lang_code,
                            voice_settings=settings.voice,
                        )
                        audio_b64 = base64.b64encode(mp3).decode("ascii") if mp3 else None
                    except Exception:
                        audio_b64 = None
                    await out_q.put(("tts", (sentence, lang_code, audio_b64)))

                async def _produce() -> None:
                    try:
                        async for evt in convo.process_turn_stream(
                            req.message,
                            source=req.source,
                            system_summary=_runtime_system_summary(tel),
                            on_event=hub.broadcast,
                        ):
                            if evt["type"] == "sentence" and settings.voice.enabled:
                                s_lang = evt.get("language", "english")
                                pending_tts.append(asyncio.create_task(_synth_and_push(evt["sentence"], s_lang)))
                            elif evt["type"] == "done":
                                if pending_tts:
                                    await asyncio.gather(*pending_tts, return_exceptions=True)
                                    pending_tts.clear()
                                await out_q.put(("evt", evt))
                            elif evt["type"] != "sentence":
                                await out_q.put(("evt", evt))
                        if pending_tts:
                            await asyncio.gather(*pending_tts, return_exceptions=True)
                    except Exception as exc:
                        await out_q.put(("err", exc))
                    finally:
                        await out_q.put(None)

                prod_task = asyncio.create_task(_produce())
                while True:
                    item = await out_q.get()
                    if item is None:
                        break
                    kind, payload = item
                    if kind == "err":
                        raise payload
                    if kind == "tts":
                        sent_text, s_lang, audio_b64 = payload
                        yield json.dumps(
                            {
                                "type": "tts_chunk",
                                "text": sent_text,
                                "language": s_lang,
                                "audio_base64": audio_b64,
                            }
                        ) + "\n"
                    else:
                        yield json.dumps(payload, default=str) + "\n"
                await prod_task
            except ProviderError as exc:
                yield json.dumps({"type": "error", "detail": str(exc)}) + "\n"
            except Exception as exc:
                yield json.dumps({"type": "error", "detail": str(exc)}) + "\n"
            finally:
                voice_state.set_state("idle")
                await hub.broadcast("state", {"state": "idle"})

        return StreamingResponse(_ndjson_gen(), media_type="application/x-ndjson")

    @app.post("/api/voice/stt")
    async def offline_stt_endpoint(audio: UploadFile = File(...)) -> dict[str, Any]:
        raw = await audio.read()
        ext = Path(audio.filename or "rec.webm").suffix or ".webm"
        res = await asyncio.to_thread(
            offline_stt.transcribe_bytes,
            raw,
            stt_lang=settings.voice.stt_lang,
            suffix=ext,
        )
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Transcription failed"))
        return res

    @app.post("/api/voice/tts")
    async def synthesize_tts(req: TTSRequest) -> Response:
        try:
            audio = await tts.synthesize_mp3(
                req.text,
                language=req.language,
                voice_settings=settings.voice,
                voice_override=req.voice_override,
                rate_override=req.rate_override,
            )
            if not audio:
                raise HTTPException(status_code=400, detail="Nothing to speak.")
            return Response(content=audio, media_type="audio/mpeg")
        except HTTPException:
            raise
        except Exception as exc:
            logger.warning("Cloud TTS failed, client may use offline fallback: %s", exc)
            raise HTTPException(status_code=503, detail=f"Neural TTS unavailable: {exc}") from exc

    @app.post("/api/voice/tts/offline")
    async def offline_tts(req: TTSRequest) -> dict[str, Any]:
        ok = await asyncio.to_thread(
            tts.speak_offline_linux, req.text, settings.voice.speech_rate
        )
        return {"ok": ok}

    @app.get("/api/weather")
    async def weather_endpoint(location: str = "") -> dict[str, Any]:
        res = await registry.execute("GET_WEATHER", {"location": location})
        return {"ok": res.ok, "summary": res.summary, **(res.data or {})}

    @app.get("/api/shortcuts")
    async def shortcuts_list_endpoint() -> dict[str, Any]:
        res = await registry.execute("APP_SHORTCUTS", {"action": "list"})
        return {"ok": res.ok, **(res.data or {})}

    @app.post("/api/shortcuts/open")
    async def shortcuts_open_endpoint(req: Request) -> dict[str, Any]:
        body = await req.json()
        res = await registry.execute("APP_SHORTCUTS", {"action": "open", "name": str(body.get("name") or "")})
        return {"ok": res.ok, "summary": res.summary}

    @app.get("/api/lan-qr")
    async def lan_qr_endpoint() -> dict[str, Any]:
        from paradox.desktop.tray import get_lan_companion_info
        from reportlab.graphics import renderSVG
        from reportlab.graphics.barcode.qr import QrCodeWidget
        from reportlab.graphics.shapes import Drawing

        info = get_lan_companion_info(int(os.environ.get("PARADOX_PORT", "8765")))
        url = info["lan_url"]
        qr = QrCodeWidget(url)
        b = qr.getBounds()
        d = Drawing(180, 180, transform=[180.0 / (b[2] - b[0]), 0, 0, 180.0 / (b[3] - b[1]), 0, 0])
        d.add(qr)
        svg_str = renderSVG.drawToString(d)
        return {**info, "qr_svg": svg_str}

    @app.get("/api/templates")
    async def templates_list_endpoint() -> dict[str, Any]:
        res = await registry.execute("PROMPT_TEMPLATES", {"action": "list"})
        return {"ok": res.ok, **(res.data or {})}

    @app.post("/api/system/media")
    async def system_media_endpoint(req: Request) -> dict[str, Any]:
        body = await req.json()
        res = await registry.execute("SYSTEM_MEDIA_CTRL", {"action": str(body.get("action") or "volume"), "value": int(body.get("value") or 50)})
        return {"ok": res.ok, "summary": res.summary}

    @app.post("/api/window/tile")
    async def window_tile_endpoint(req: Request) -> dict[str, Any]:
        body = await req.json()
        res = await registry.execute("WINDOW_TILE_PRESET", {"preset": str(body.get("preset") or "split")})
        return {"ok": res.ok, "summary": res.summary}

    @app.post("/api/voice/quick")
    async def quick_voice_endpoint(req: Request) -> dict[str, Any]:
        body = await req.json()
        if "speech_rate" in body and body["speech_rate"] is not None:
            settings.voice.speech_rate = max(0.75, min(1.5, float(body["speech_rate"])))
        if "enabled" in body and body["enabled"] is not None:
            settings.voice.enabled = bool(body["enabled"])
        save_settings(settings, settings_path)
        return {"ok": True, "speech_rate": settings.voice.speech_rate, "enabled": settings.voice.enabled}

    @app.post("/api/voice/stop")
    async def stop_voice() -> dict[str, Any]:
        tts.stop_offline()
        voice_state.set_state("idle")
        await hub.broadcast("stop_all", {"state": "idle"})
        return {"ok": True, "state": "idle"}

    @app.get("/api/history")
    async def get_history(limit: int = 40) -> dict[str, Any]:
        return {"messages": store.get_recent_messages(limit=max(1, min(limit, 200)))}

    @app.delete("/api/history")
    async def clear_history() -> dict[str, Any]:
        deleted = convo.clear_conversation()
        await hub.broadcast("history_cleared", {"deleted": deleted})
        return {"ok": True, "deleted": deleted}

    @app.get("/api/memories")
    async def get_memories(category: str | None = None) -> dict[str, Any]:
        return {"memories": store.list_memories(category=category)}

    @app.post("/api/memories")
    async def create_memory(req: MemoryCreateRequest) -> dict[str, Any]:
        try:
            item = store.upsert_memory(req.category, req.key, req.value)
            return {"memory": item}
        except SensitiveDataError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.put("/api/memories/{memory_id}")
    async def update_memory(memory_id: int, req: MemoryUpdateRequest) -> dict[str, Any]:
        try:
            item = store.update_memory_by_id(memory_id, req.value, key=req.key, category=req.category)
        except SensitiveDataError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        return {"memory": item}

    @app.delete("/api/memories/{memory_id}")
    async def delete_memory(memory_id: int) -> dict[str, Any]:
        deleted = store.delete_memory(memory_id)
        if not deleted:
            raise HTTPException(status_code=404, detail="Memory not found")
        return {"ok": True}

    @app.get("/api/tools")
    async def list_tools() -> dict[str, Any]:
        return {"tools": registry.list_tools()}

    @app.get("/api/apps")
    async def list_apps(q: str = "") -> dict[str, Any]:
        discovery = AppDiscovery()
        usage = {r["app_name"]: r["launch_count"] for r in store.get_frequent_apps(limit=50)}
        apps = await asyncio.to_thread(discovery.find_best, q, usage)
        return {
            "apps": [
                {"name": a.name, "desktop_id": a.desktop_id, "generic_name": a.generic_name}
                for a in apps
            ],
            "frequent": store.get_frequent_apps(limit=8),
        }

    @app.get("/api/apps/windows")
    async def list_live_windows() -> dict[str, Any]:
        win_res = await list_desktop_windows()
        media_res = await list_media_players()
        return {
            "windows": win_res.get("windows") or [],
            "atspi_ok": bool(win_res.get("atspi_ok")),
            "media_players": media_res.get("players") or [],
        }

    @app.get("/api/apps/inspect")
    async def inspect_live_app(app_name: str = "", max_nodes: int = 50) -> dict[str, Any]:
        return await inspect_app_ui(app_query=app_name, max_nodes=max_nodes)

    @app.get("/api/cli-hub/status")
    async def cli_hub_status() -> dict[str, Any]:
        installed = await asyncio.to_thread(list_installed_cli_anything)
        return {"hub_ready": find_cli_hub() is not None, "installed": installed}

    @app.get("/api/cli-hub/search")
    async def cli_hub_search_endpoint(q: str = "", mode: str = "search") -> dict[str, Any]:
        return await search_cli_hub(query=q, mode=mode)

    @app.post("/api/media/control")
    async def control_media_endpoint(req: MediaControlRequest) -> dict[str, Any]:
        res = await control_media(action=req.action, player_query=req.player)
        if not res.get("ok"):
            raise HTTPException(status_code=400, detail=str(res.get("error") or "Media control failed"))
        return res

    @app.get("/api/macros")
    async def list_macros_endpoint() -> dict[str, Any]:
        return {"macros": store.list_macros()}

    @app.post("/api/macros")
    async def create_macro_endpoint(req: MacroCreateRequest) -> dict[str, Any]:
        try:
            saved = store.save_macro(req.name, req.steps, description=req.description)
            return {"macro": saved}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/macros/{name}/run")
    async def run_macro_endpoint(name: str) -> dict[str, Any]:
        res = await registry.execute("MACRO_RUN", {"name": name}, confirmed=False)
        if res.requires_confirmation:
            return {"ok": False, "requires_confirmation": True, "confirmation_prompt": res.confirmation_prompt, "data": res.data}
        if not res.ok:
            raise HTTPException(status_code=400, detail=res.summary)
        return {"ok": True, "summary": res.summary, "data": res.data}

    @app.delete("/api/macros/{name}")
    async def delete_macro_endpoint(name: str) -> dict[str, Any]:
        if not store.delete_macro(name):
            raise HTTPException(status_code=404, detail="Macro not found")
        return {"ok": True}

    @app.get("/api/audit")
    async def list_audit_endpoint(limit: int = 30) -> dict[str, Any]:
        return {"entries": store.list_audit_entries(limit=limit)}

    @app.get("/api/routines")
    async def list_routines_endpoint() -> dict[str, Any]:
        return {"routines": store.list_routines()}

    @app.delete("/api/routines/{name}")
    async def delete_routine_endpoint(name: str) -> dict[str, Any]:
        if not store.delete_routine(name):
            raise HTTPException(status_code=404, detail="Routine not found")
        return {"ok": True}

    @app.get("/api/calendar")
    async def list_calendar_endpoint(days: int = 7) -> dict[str, Any]:
        return {"events": await get_all_events(calendar_ics_path, days=days)}

    @app.post("/api/hotkey/trigger")
    async def trigger_hotkey_endpoint() -> dict[str, Any]:
        await hub.broadcast("hotkey_trigger", {"action": "toggle_listen"})
        return {"ok": True}

    @app.post("/api/dock/hide")
    async def hide_dock_endpoint() -> dict[str, Any]:
        await hub.broadcast("dock_visibility", {"visible": False})
        return {"ok": True, "visible": False}

    @app.post("/api/dock/show")
    async def show_dock_endpoint() -> dict[str, Any]:
        launch_res = await asyncio.to_thread(launch_tray_dock, int(os.environ.get("PARADOX_PORT", "8765")))
        await hub.broadcast("dock_visibility", {"visible": True})
        return {"ok": True, "visible": True, "launch": launch_res}

    @app.post("/api/tray/launch")
    async def launch_tray_endpoint() -> dict[str, Any]:
        res = await asyncio.to_thread(launch_tray_dock, int(os.environ.get("PARADOX_PORT", "8765")))
        await hub.broadcast("dock_visibility", {"visible": True})
        return res

    @app.post("/api/vision/circle-overlay")
    async def launch_circle_overlay_endpoint() -> dict[str, Any]:
        return await asyncio.to_thread(launch_circle_overlay, int(os.environ.get("PARADOX_PORT", "8765")))

    @app.post("/api/vision/circle-search")
    async def circle_search_endpoint(req: CircleSearchRequest) -> dict[str, Any]:
        from paradox.vision.circle_search import crop_region_from_png, run_circle_action

        png_bytes = b""
        if req.screenshot_path:
            p = Path(req.screenshot_path)
            if p.is_file():
                png_bytes = p.read_bytes()
        if not png_bytes:
            shot = await asyncio.to_thread(screen_mgr.capture_screen)
            if not shot.ok:
                raise HTTPException(status_code=500, detail=shot.error or "Screen capture failed.")
            png_bytes = shot.png_bytes

        cropped = await asyncio.to_thread(
            crop_region_from_png,
            png_bytes,
            req.x,
            req.y,
            req.width,
            req.height,
            output_dir=screenshots_dir,
        )
        if not cropped.get("ok"):
            raise HTTPException(status_code=400, detail=cropped.get("error") or "Invalid crop box.")

        res = await run_circle_action(
            req.action,
            crop_bytes=cropped["png_bytes"],
            router=router,
            web_state=web_state,
            prompt=req.prompt,
            blender_dir=blender_dir,
        )
        res["artifact_url"] = cropped["artifact_url"]
        res["box"] = cropped["box"]
        await hub.broadcast("circle_result", {k: v for k, v in res.items() if k != "png_bytes"})
        return {k: v for k, v in res.items() if k != "png_bytes"}

    @app.get("/api/system/lan-info")
    async def lan_info_endpoint() -> dict[str, Any]:
        return await asyncio.to_thread(get_lan_companion_info, int(os.environ.get("PARADOX_PORT", "8765")))

    @app.get("/api/backup/export")
    async def backup_export_endpoint() -> dict[str, Any]:
        from dataclasses import asdict
        return {
            "version": "1.0",
            "settings": asdict(settings),
            "memories": store.list_memories(),
            "macros": store.list_macros(),
            "routines": store.list_routines(),
        }

    @app.post("/api/backup/restore")
    async def backup_restore_endpoint(payload: dict[str, Any]) -> dict[str, Any]:
        restored_mem = 0
        for m in payload.get("memories") or []:
            try:
                store.upsert_memory(m["category"], m["key"], m["value"])
                restored_mem += 1
            except Exception:
                continue
        restored_mac = 0
        for mc in payload.get("macros") or []:
            try:
                store.save_macro(mc["name"], mc["steps"], description=mc.get("description", ""))
                restored_mac += 1
            except Exception:
                continue
        restored_rt = 0
        for rt in payload.get("routines") or []:
            try:
                store.save_routine(rt["name"], rt["time_hhmm"], rt["task_prompt"], days=rt.get("days", "daily"), enabled=rt.get("enabled", True))
                restored_rt += 1
            except Exception:
                continue
        return {"ok": True, "memories": restored_mem, "macros": restored_mac, "routines": restored_rt}

    @app.get("/api/reminders")
    async def get_reminders(status: str | None = None) -> dict[str, Any]:
        return {"reminders": store.list_reminders(status=status)}

    @app.post("/api/reminders")
    async def create_reminder(req: ReminderCreateRequest) -> dict[str, Any]:
        item = store.add_reminder(req.title, req.due_at)
        return {"reminder": item}

    @app.delete("/api/reminders/{reminder_id}")
    async def delete_reminder_endpoint(reminder_id: int) -> dict[str, Any]:
        if not store.delete_reminder(reminder_id):
            raise HTTPException(status_code=404, detail="Reminder not found")
        return {"ok": True}

    @app.post("/api/tasks/confirm")
    async def confirm_task(req: TaskConfirmRequest) -> dict[str, Any]:
        if planner.pending_task is None:
            raise HTTPException(status_code=404, detail="No pending task awaiting confirmation")
        tel = await asyncio.to_thread(get_cached_telemetry)
        res = await convo.resolve_pending_task(
            approved=req.approved,
            system_summary=_runtime_system_summary(tel),
            on_event=hub.broadcast,
        )
        return res

    @app.post("/api/vision/screen-frame")
    async def upload_screen_frame(req: FrameUploadRequest) -> dict[str, Any]:
        raw = req.image_base64.split(",", 1)[-1]
        try:
            img_bytes = base64.b64decode(raw, validate=True)
            info = screen_mgr.update_hud_frame(img_bytes)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"Invalid screen frame: {exc}") from exc
        await hub.broadcast("screen_indicator", {"active": True})
        return {"ok": True, **info}

    @app.post("/api/vision/screen-share/stop")
    async def stop_screen_share() -> dict[str, Any]:
        screen_mgr.clear_hud_frame()
        await hub.broadcast("screen_indicator", {"active": False})
        return {"ok": True}

    @app.post("/api/vision/authorize-input")
    async def authorize_input() -> dict[str, Any]:
        if not input_ctrl.is_wayland():
            return {"ok": True, "mode": "x11", "detail": "X11 xdotool input ready."}
        ok, detail = await asyncio.to_thread(input_ctrl.ensure_wayland_portal)
        return {"ok": ok, "mode": "wayland_portal", "detail": detail}

    @app.get("/api/vision/artifact/{kind}/{filename}")
    async def get_vision_artifact(kind: str, filename: str) -> FileResponse:
        if kind not in {"screenshots", "camera", "phone", "blender"}:
            raise HTTPException(status_code=400, detail="Invalid artifact category.")
        safe_name = Path(filename).name
        if safe_name != filename or not safe_name:
            raise HTTPException(status_code=400, detail="Invalid filename.")
        base_dir = (
            screenshots_dir if kind == "screenshots"
            else camera_dir if kind == "camera"
            else blender_dir if kind == "blender"
            else phone_dir
        )
        target = (base_dir / safe_name).resolve()
        if base_dir.resolve() not in target.parents or not target.is_file():
            raise HTTPException(status_code=404, detail="Artifact not found.")
        return FileResponse(target)

    @app.get("/api/docs/view")
    async def view_generated_document(path: str) -> FileResponse:
        try:
            target = _resolve_safe_path(path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if target.suffix.lower() not in {".pdf", ".docx", ".pptx", ".md", ".txt"} or not target.is_file():
            raise HTTPException(status_code=404, detail="Document not found or unsupported type.")
        return FileResponse(target)

    @app.get("/api/whatsapp/status")
    async def whatsapp_status_endpoint(connect: bool = False) -> dict[str, Any]:
        return await wa_bridge.get_status(connect_if_needed=connect)

    @app.post("/api/whatsapp/connect")
    async def whatsapp_connect_endpoint() -> dict[str, Any]:
        st = await wa_bridge.connect()
        await hub.broadcast("whatsapp_status", st)
        return st

    @app.post("/api/whatsapp/disconnect")
    async def whatsapp_disconnect_endpoint() -> dict[str, Any]:
        await wa_bridge.close()
        st = {"state": "disconnected", "connected": False, "qr_data_url": None}
        await hub.broadcast("whatsapp_status", st)
        return st

    @app.get("/api/whatsapp/contacts")
    async def whatsapp_contacts_endpoint(q: str = "") -> dict[str, Any]:
        res = await wa_bridge.search_contacts(q, limit=12)
        if res.get("ok"):
            return res
        saved = [
            {"name": m["key"], "preview": m["value"]}
            for m in store.list_memories(category="whatsapp_contacts")
            if not q or q.lower() in m["key"].lower() or q.lower() in m["value"].lower()
        ]
        return {"ok": True, "source": "memory_fallback", "contacts": saved, "bridge_error": res.get("error")}

    @app.get("/api/mcp/servers")
    async def mcp_servers_endpoint() -> dict[str, Any]:
        return mcp_mgr.status()

    @app.post("/api/mcp/servers/{name}/refresh")
    async def mcp_refresh_endpoint(name: str) -> dict[str, Any]:
        return await mcp_mgr.connect_server(name, registry)

    @app.websocket("/ws")
    async def websocket_endpoint(ws: WebSocket) -> None:
        client_host = ws.client.host if ws.client else None
        ok, _ = _is_authorized_request(ws.headers, ws.query_params, ws.cookies, client_host)
        if not ok:
            await ws.close(code=4401)
            return
        await hub.connect(ws)
        try:
            tel = await asyncio.to_thread(collect_telemetry)
            await ws.send_json({"event": "telemetry", "data": tel})
            await ws.send_json({"event": "state", "data": {"state": voice_state.state}})
            if planner.last_task is not None:
                await ws.send_json({"event": "task_update", "data": planner.last_task.to_dict()})
            while True:
                msg = await ws.receive_json()
                if msg.get("type") == "state" and msg.get("state") in {"idle", "listening", "thinking", "speaking"}:
                    voice_state.set_state(msg["state"])
                    await hub.broadcast("state", {"state": voice_state.state})
        except WebSocketDisconnect:
            hub.disconnect(ws)
        except Exception:
            hub.disconnect(ws)

    return app


app = create_app()
