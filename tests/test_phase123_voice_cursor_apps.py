"""Comprehensive Phase 1-3 tests: MSG_AUDIO, command exit_code checks, mspaint/apps/windows, drag/draw/cursor/visibility, non-blocking voice handler, and mp3_to_wav_16k."""

from __future__ import annotations

import asyncio
import base64
import io
import json
import math
import struct
import wave
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import av
import numpy as np
import pytest
from PIL import Image, ImageDraw

from paradox.server.app import create_app, mp3_to_wav_16k
from paradox.planner.engine import _SERIAL_TOOLS, planner_instructions
from paradox.server.node_bridge import NodeBridgeManager, _check_command_ok
from paradox.server.node_crypto import (
    DIR_C2S,
    DIR_S2C,
    MAX_AUDIO_BYTES,
    MAX_META_LEN,
    MSG_AUDIO,
    MSG_JSON,
    PnpProtocolError,
    SessionCipher,
    decode_audio_payload,
    decode_header,
    derive_session_keys,
    encode_audio_payload,
    encode_header,
)
from paradox.tools.safety_probe import SafetyProbe
from paradox.tools.vision_tools import compute_frame_changed


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[bytes] = []
        self.closed_code: int | None = None

    async def send_bytes(self, data: bytes) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000) -> None:
        self.closed_code = code


def _make_cipher_pair(device_id: str = "win-1", session_id: str = "sid-1"):
    c2s, s2c = derive_session_keys(b"\x55" * 32, b"\x11" * 32, b"\x22" * 32, device_id, session_id)
    s_cipher = SessionCipher(s2c, c2s, DIR_S2C, DIR_C2S)
    c_cipher = SessionCipher(c2s, s2c, DIR_C2S, DIR_S2C)
    return s_cipher, c_cipher


def _jpeg_bytes(draw_rect: bool = False) -> bytes:
    img = Image.new("RGB", (320, 240), color=(255, 255, 255))
    if draw_rect:
        d = ImageDraw.Draw(img)
        d.rectangle([40, 40, 240, 180], outline=(0, 0, 255), width=4)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _make_mp3_tone(freq_hz: float = 440.0, duration_s: float = 0.25, sample_rate: int = 44100) -> bytes:
    out_buf = io.BytesIO()
    with av.open(out_buf, mode="w", format="mp3") as container:
        stream = container.add_stream("mp3", rate=sample_rate)
        stream.layout = "mono"
        n_samples = int(sample_rate * duration_s)
        t = np.arange(n_samples, dtype=np.float32) / float(sample_rate)
        samples = (0.35 * np.sin(2.0 * math.pi * freq_hz * t)).reshape(1, -1)
        frame = av.AudioFrame.from_ndarray(samples, format="fltp", layout="mono")
        frame.sample_rate = sample_rate
        for packet in stream.encode(frame):
            container.mux(packet)
        for packet in stream.encode(None):
            container.mux(packet)
    return out_buf.getvalue()


def test_msg_audio_framing_and_cipher_round_trip() -> None:
    meta = {"format": "wav", "sample_rate": 16000, "channels": 1, "lang": "en-IN", "text": "hello"}
    audio = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 64

    payload = encode_audio_payload(meta, audio)
    out_meta, out_audio = decode_audio_payload(payload)
    assert out_meta == meta
    assert out_audio == audio

    # Header & SessionCipher AEAD round-trip
    hdr = encode_header(DIR_C2S, MSG_AUDIO, 7, 0)
    assert decode_header(hdr) == (1, DIR_C2S, MSG_AUDIO, 7, 0)

    s_cipher, c_cipher = _make_cipher_pair()
    pkt = c_cipher.encrypt(MSG_AUDIO, payload)
    kind, seq, pt = s_cipher.decrypt(pkt)
    assert kind == MSG_AUDIO and seq == 1
    dm, da = decode_audio_payload(pt)
    assert dm == meta and da == audio

    # Tampered ciphertext on seq=2 rejected without advancing seq
    pkt2 = c_cipher.encrypt(MSG_AUDIO, payload)
    bad = bytearray(pkt2)
    bad[-1] ^= 0x55
    with pytest.raises(PnpProtocolError, match="tag"):
        s_cipher.decrypt(bytes(bad))
    assert s_cipher.last_rx_seq == 1
    assert s_cipher.decrypt(pkt2)[1] == 2

    # Oversized audio rejected on encode and decode
    huge = b"\x00" * (MAX_AUDIO_BYTES + 1)
    with pytest.raises(PnpProtocolError, match="size limit"):
        encode_audio_payload({"format": "wav"}, huge)

    valid_meta_bytes = b"{}"
    fake_huge_buf = struct.pack(">I", len(valid_meta_bytes)) + valid_meta_bytes + huge
    with pytest.raises(PnpProtocolError, match="size limit"):
        decode_audio_payload(fake_huge_buf)

    # Oversized metadata / truncated / non-object JSON rejected
    with pytest.raises(PnpProtocolError, match="metadata"):
        encode_audio_payload({"pad": "x" * (MAX_META_LEN + 1)}, b"abc")
    with pytest.raises(PnpProtocolError):
        decode_audio_payload(b"\x00\x00")
    with pytest.raises(PnpProtocolError):
        decode_audio_payload(struct.pack(">I", 2) + b"[]")
    with pytest.raises(PnpProtocolError):
        decode_audio_payload(struct.pack(">I", 50) + b"{}")
    with pytest.raises(PnpProtocolError, match="object"):
        encode_audio_payload(["not-a-dict"], b"abc")  # type: ignore[arg-type]


def test_check_command_ok_and_open_target_regression_rows_5_6() -> None:
    # Unit checks for _check_command_ok
    ok_zero = {"ok": True, "data": {"exit_code": 0, "stdout": "fine", "stderr": "", "timed_out": False}}
    assert _check_command_ok(ok_zero)["ok"] is True

    fail_exit = {"ok": True, "data": {"exit_code": 1, "stdout": "", "stderr": "Start-Process: not found"}}
    norm_fail = _check_command_ok(fail_exit)
    assert norm_fail["ok"] is False and "not found" in norm_fail["error"]

    fail_exit_no_stderr = {"ok": True, "data": {"exit_code": 2, "stdout": "", "stderr": ""}}
    assert _check_command_ok(fail_exit_no_stderr)["ok"] is False
    assert "2" in _check_command_ok(fail_exit_no_stderr)["error"]

    fail_timeout = {"ok": True, "data": {"exit_code": 0, "timed_out": True, "stderr": ""}}
    assert _check_command_ok(fail_timeout)["ok"] is False
    assert "timed out" in _check_command_ok(fail_timeout)["error"].lower()

    async def _run() -> None:
        bridge = NodeBridgeManager(safety_probe=SafetyProbe())
        s_cipher, c_cipher = _make_cipher_pair("win-1", "sid-1")
        ws = _FakeWS()
        sess = bridge.register_session("win-1", "sid-1", s_cipher, ws, metadata={"os": "windows"})
        bridge.set_target("win-1")

        recorded: list[tuple[str, dict[str, Any]]] = []
        stop = asyncio.Event()

        async def _responder() -> None:
            cursor = 0
            while not stop.is_set():
                if cursor < len(ws.sent):
                    pkt = ws.sent[cursor]
                    cursor += 1
                    _, _, pt = c_cipher.decrypt(pkt)
                    req = json.loads(pt.decode())
                    if req.get("type") != "rpc_request":
                        continue
                    act = req["action"]
                    args = req.get("args") or {}
                    recorded.append((act, args))
                    if act == "open_app" and args.get("target") == "whatsapp and send hi message":
                        resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": False, "error": "binary not found"}
                    elif act == "run_command" and "whatsapp and send hi message" in str(args.get("cmd", "")):
                        # Live bug from audit rows 5-6: Rust run_command returned ok=True with exit_code=1!
                        resp = {
                            "type": "rpc_response",
                            "req_id": req["req_id"],
                            "ok": True,
                            "data": {"exit_code": 1, "stdout": "", "stderr": "Start-Process: Cannot find path 'whatsapp and send hi message'", "timed_out": False},
                        }
                    elif act == "list_apps":
                        resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": True, "data": {"apps": [{"name": "WhatsApp", "target": "whatsapp:"}]}}
                    elif act == "open_app" and args.get("target") == "mspaint.exe":
                        resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": True, "data": {"launched": True}}
                    elif act == "focus_window":
                        resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": True, "data": {"focused": args.get("query")}}
                    elif act == "open_app" and args.get("target") == "msedge.exe":
                        resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": True, "data": {"launched": True}}
                    elif act == "run_command" and "ms-screenclip:" in str(args.get("cmd", "")):
                        resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": True, "data": {"exit_code": 0}}
                    else:
                        resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": True, "data": {"exit_code": 0}}
                    await bridge.handle_encrypted_packet(sess, c_cipher.encrypt(MSG_JSON, json.dumps(resp).encode()))
                else:
                    await asyncio.sleep(0.005)

        worker = asyncio.create_task(_responder())
        try:
            # 1. Bogus compound natural-language string MUST fail with real stderr and NOT fuzzy-launch WhatsApp!
            bad_res = await bridge.open_target_on_node("whatsapp and send hi message")
            assert bad_res["ok"] is False
            assert "Cannot find path" in str(bad_res.get("error", ""))
            assert not any(a == "list_apps" for a, _ in recorded)

            # 2. mspaint maps directly to mspaint.exe and polls focus_window("Paint")
            recorded.clear()
            paint_res = await bridge.open_target_on_node("mspaint")
            assert paint_res["ok"] is True
            assert recorded[0] == ("open_app", {"target": "mspaint.exe"})
            assert any(a == "focus_window" and args.get("query") == "Paint" for a, args in recorded)

            # 3. ms paint / paint.exe / msedge / snipping tool mappings
            recorded.clear()
            assert (await bridge.open_target_on_node("msedge"))["ok"] is True
            assert recorded[0] == ("open_app", {"target": "msedge.exe"})

            recorded.clear()
            assert (await bridge.open_target_on_node("snipping tool"))["ok"] is True
            assert any(a == "run_command" and "ms-screenclip:" in str(args.get("cmd", "")) for a, args in recorded)
        finally:
            stop.set()
            await worker

    asyncio.run(_run())


def test_app_control_native_rpcs_and_close_exit_code(tmp_path: Path) -> None:
    async def _run() -> None:
        app = create_app(db_path=tmp_path / "m.db", settings_path=tmp_path / "s.json", enable_telemetry_loop=False)
        reg = app.state.paradox["registry"]
        nb = app.state.paradox["node_bridge"]
        s_cipher, c_cipher = _make_cipher_pair("win-2", "sid-2")
        ws = _FakeWS()
        sess = nb.register_session("win-2", "sid-2", s_cipher, ws, metadata={"os": "windows"})
        nb.set_target("win-2")

        recorded: list[tuple[str, dict[str, Any]]] = []
        mode = {"native_ok": True, "close_exit": 1}
        stop = asyncio.Event()

        async def _responder() -> None:
            cursor = 0
            while not stop.is_set():
                if cursor < len(ws.sent):
                    pkt = ws.sent[cursor]
                    cursor += 1
                    _, _, pt = c_cipher.decrypt(pkt)
                    req = json.loads(pt.decode())
                    if req.get("type") != "rpc_request":
                        continue
                    act = req["action"]
                    args = req.get("args") or {}
                    recorded.append((act, args))
                    if act == "list_apps":
                        if mode["native_ok"]:
                            resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": True, "data": {"apps": [{"name": "Paint", "target": "mspaint.exe"}, {"name": "Notepad", "target": "notepad.exe"}]}}
                        else:
                            resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": False, "error": "unsupported"}
                    elif act == "list_windows":
                        if mode["native_ok"]:
                            resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": True, "data": {"windows": [{"app": "mspaint", "title": "Untitled - Paint"}]}}
                        else:
                            resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": False, "error": "unknown action"}
                    elif act == "focus_window":
                        if mode["native_ok"]:
                            resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": True, "data": {"focused": True}}
                        else:
                            resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": False, "error": "unknown action"}
                    elif act == "run_command" and "Stop-Process" in str(args.get("cmd", "")):
                        resp = {
                            "type": "rpc_response",
                            "req_id": req["req_id"],
                            "ok": True,
                            "data": {"exit_code": mode["close_exit"], "stderr": "Cannot find a process with the name 'ghost'"},
                        }
                    else:
                        resp = {"type": "rpc_response", "req_id": req["req_id"], "ok": True, "data": {"exit_code": 0, "stdout": "mspaint: Untitled - Paint\n"}}
                    await nb.handle_encrypted_packet(sess, c_cipher.encrypt(MSG_JSON, json.dumps(resp).encode()))
                else:
                    await asyncio.sleep(0.005)

        worker = asyncio.create_task(_responder())
        try:
            # Native happy paths
            r_da = await reg.execute("DISCOVER_APPS", {"query": "paint"})
            assert r_da.ok is True and r_da.data["source"] == "node_list_apps"
            assert r_da.data["apps"][0]["name"] == "Paint"

            r_lw = await reg.execute("LIST_WINDOWS", {})
            assert r_lw.ok is True and r_lw.data["source"] == "node_list_windows"
            assert r_lw.data["windows"][0]["title"] == "Untitled - Paint"

            r_sw = await reg.execute("SWITCH_WINDOW", {"title_query": "Paint"})
            assert r_sw.ok is True and r_sw.data["source"] == "node_focus_window"

            # Fallback paths when node doesn't support native RPCs
            mode["native_ok"] = False
            r_da_fb = await reg.execute("DISCOVER_APPS", {"query": "paint"})
            assert r_da_fb.ok is True and r_da_fb.data["source"] == "fallback"

            r_lw_fb = await reg.execute("LIST_WINDOWS", {})
            assert r_lw_fb.ok is True and r_lw_fb.data["source"] == "powershell_fallback"

            r_sw_fb = await reg.execute("SWITCH_WINDOW", {"title_query": "Paint"})
            assert r_sw_fb.ok is True and r_sw_fb.data["source"] == "powershell_fallback"

            # CLOSE_APP catches non-zero exit_code even when ok=True
            r_cl_fail = await reg.execute("CLOSE_APP", {"app_name": "ghost"}, confirmed=True)
            assert r_cl_fail.ok is False and "ghost" in r_cl_fail.error

            mode["close_exit"] = 0
            r_cl_ok = await reg.execute("CLOSE_APP", {"app_name": "mspaint"}, confirmed=True)
            assert r_cl_ok.ok is True
        finally:
            stop.set()
            await worker

    asyncio.run(_run())


def test_drag_draw_click_screen_changed_overlay_and_visibility(tmp_path: Path) -> None:
    blank = _jpeg_bytes(draw_rect=False)
    drawn = _jpeg_bytes(draw_rect=True)
    assert compute_frame_changed(blank, blank) is False
    assert compute_frame_changed(blank, drawn) is True
    assert compute_frame_changed(b"", drawn) is False

    async def _run() -> None:
        app = create_app(db_path=tmp_path / "v.db", settings_path=tmp_path / "vs.json", screenshots_dir=tmp_path / "shots", enable_telemetry_loop=False)
        reg = app.state.paradox["registry"]
        nb = app.state.paradox["node_bridge"]
        s_cipher, c_cipher = _make_cipher_pair("win-3", "sid-3")
        ws = _FakeWS()
        sess = nb.register_session("win-3", "sid-3", s_cipher, ws, metadata={"os": "windows"})
        nb.set_target("win-3")

        vis_events: list[bool] = []
        cursor_events: list[dict[str, Any]] = []
        rpc_seen: list[tuple[str, dict[str, Any]]] = []
        shot_seq = {"idx": 0, "frames": [blank, drawn], "fail_shot": False}
        stop = asyncio.Event()

        async def _responder() -> None:
            cursor = 0
            while not stop.is_set():
                if cursor < len(ws.sent):
                    pkt = ws.sent[cursor]
                    cursor += 1
                    _, _, pt = c_cipher.decrypt(pkt)
                    msg = json.loads(pt.decode())
                    mtype = msg.get("type")
                    if mtype == "window_visibility":
                        vis_events.append(bool(msg["visible"]))
                        continue
                    if mtype == "overlay_cursor":
                        cursor_events.append(msg)
                        continue
                    if mtype != "rpc_request":
                        continue
                    act = msg["action"]
                    args = msg.get("args") or {}
                    rpc_seen.append((act, args))
                    if act == "screenshot":
                        if shot_seq["fail_shot"]:
                            resp = {"type": "rpc_response", "req_id": msg["req_id"], "ok": False, "error": "capture error"}
                        else:
                            frames = shot_seq["frames"]
                            img = frames[min(shot_seq["idx"], len(frames) - 1)]
                            shot_seq["idx"] += 1
                            resp = {
                                "type": "rpc_response",
                                "req_id": msg["req_id"],
                                "ok": True,
                                "data": {"width": 320, "height": 240, "source": "mock", "jpeg_b64": base64.b64encode(img).decode()},
                            }
                    else:
                        resp = {"type": "rpc_response", "req_id": msg["req_id"], "ok": True, "data": {"ok": True}}
                    await nb.handle_encrypted_packet(sess, c_cipher.encrypt(MSG_JSON, json.dumps(resp).encode()))
                else:
                    await asyncio.sleep(0.005)

        worker = asyncio.create_task(_responder())
        try:
            # 1. DRAG_MOUSE where screen visibly changes -> screen_changed=True, no warning
            r_drag = await reg.execute("DRAG_MOUSE", {"x1": 40, "y1": 40, "x2": 240, "y2": 180, "label": "Rectangle"})
            await asyncio.sleep(0.02)
            assert r_drag.ok is True and r_drag.data["screen_changed"] is True
            assert "WARNING" not in r_drag.summary
            assert any(a == "drag_mouse" and args["x2"] == 240 and args["steps"] == 14 for a, args in rpc_seen)
            assert any(c["action"] == "drag" and c["label"] == "Rectangle" for c in cursor_events)
            # Companion stays hidden across the entire before -> drag -> after cycle (no mid-action pop-up!).
            assert vis_events == [False, True]

            # 2. DRAW_PATH where screen does NOT change -> screen_changed=False + warning!
            shot_seq.update({"idx": 0, "frames": [blank, blank], "fail_shot": False})
            vis_events.clear()
            cursor_events.clear()
            r_draw = await reg.execute("DRAW_PATH", {"points": [[10, 10], [50, 20], [80, 90]], "label": "triangle"})
            await asyncio.sleep(0.02)
            assert r_draw.ok is True and r_draw.data["screen_changed"] is False
            assert "did NOT visibly change" in r_draw.summary
            assert any(a == "draw_path" and len(args["points"]) == 3 for a, args in rpc_seen)
            assert any(c["action"] == "draw" and c["label"] == "triangle" for c in cursor_events)
            assert vis_events == [False, True]

            # 3. Invalid DRAW_PATH rejected cleanly
            assert (await reg.execute("DRAW_PATH", {"points": [[10, 10]]})).ok is False

            # 4. CLICK_SCREEN emits overlay_cursor and reports screen_changed=False cleanly
            shot_seq.update({"idx": 0, "frames": [blank, blank], "fail_shot": False})
            cursor_events.clear()
            r_clk = await reg.execute("CLICK_SCREEN", {"x": 100, "y": 100})
            await asyncio.sleep(0.02)
            assert r_clk.ok is True and r_clk.data["screen_changed"] is False
            assert "did NOT visibly change" in r_clk.summary
            assert any(c["action"] == "click" and c["x"] == 100 for c in cursor_events)

            # 5. Window visibility ALWAYS restored even when screenshot fails
            shot_seq.update({"idx": 0, "fail_shot": True})
            vis_events.clear()
            r_fail = await reg.execute("SCREENSHOT", {})
            await asyncio.sleep(0.02)
            assert r_fail.ok is False
            assert vis_events == [False, True]
        finally:
            stop.set()
            await worker

    asyncio.run(_run())


def test_msg_audio_non_blocking_handler_and_barge_in_cancels() -> None:
    async def _run() -> None:
        started = asyncio.Event()
        cancelled = asyncio.Event()
        got: dict[str, Any] = {}

        async def _slow_audio(session, meta, audio_bytes):
            got["meta"] = meta
            got["bytes"] = audio_bytes
            started.set()
            try:
                await asyncio.sleep(10.0)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        bridge = NodeBridgeManager(safety_probe=SafetyProbe(), audio_handler=_slow_audio)
        s_cipher, c_cipher = _make_cipher_pair("win-a", "sid-a")
        ws = _FakeWS()
        sess = bridge.register_session("win-a", "sid-a", s_cipher, ws)
        bridge.set_target("win-a")

        payload = encode_audio_payload({"format": "wav", "lang": "en-IN"}, b"fakewav")
        # Must return immediately (non-blocking)!
        res = await asyncio.wait_for(
            bridge.handle_encrypted_packet(sess, c_cipher.encrypt(MSG_AUDIO, payload)),
            timeout=0.5,
        )
        assert res["type"] == "voice_audio"
        assert sess.stats["audio_rx"] == 1

        await asyncio.wait_for(started.wait(), timeout=0.5)
        assert got["meta"]["lang"] == "en-IN" and got["bytes"] == b"fakewav"

        # barge_in MUST cancel active audio task instantaneously!
        bi = await bridge.barge_in("win-a", reason="user_interrupt")
        await asyncio.wait_for(cancelled.wait(), timeout=0.5)
        assert bi["cancelled_audio"] == 1

        # Inbound barge_in from node also cancels active audio task!
        started.clear()
        cancelled.clear()
        await bridge.handle_encrypted_packet(sess, c_cipher.encrypt(MSG_AUDIO, payload))
        await asyncio.wait_for(started.wait(), timeout=0.5)
        await bridge.handle_encrypted_packet(
            sess,
            c_cipher.encrypt(MSG_JSON, json.dumps({"type": "barge_in", "reason": "hotkey"}).encode()),
        )
        await asyncio.wait_for(cancelled.wait(), timeout=0.5)
        assert sess.stats["audio_rx"] == 2

    asyncio.run(_run())


def test_mp3_to_wav_16k_round_trip() -> None:
    assert mp3_to_wav_16k(b"") == b""
    mp3_bytes = _make_mp3_tone(freq_hz=440.0, duration_s=0.3, sample_rate=44100)
    assert len(mp3_bytes) > 200

    wav_bytes = mp3_to_wav_16k(mp3_bytes)
    assert wav_bytes[:4] == b"RIFF" and wav_bytes[8:12] == b"WAVE"
    with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == 16000
        frames = wf.readframes(wf.getnframes())
        samples = np.frombuffer(frames, dtype=np.int16)
        assert 4000 <= len(samples) <= 6000
        assert float(np.abs(samples).max()) > 1000.0


def test_app_audio_handler_end_to_end_and_stop_phrase(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        app = create_app(db_path=tmp_path / "a.db", settings_path=tmp_path / "as.json", enable_telemetry_loop=False)
        nb = app.state.paradox["node_bridge"]
        stt = app.state.paradox["offline_stt"]
        convo = app.state.paradox["convo"]
        tts = app.state.paradox["tts"]

        mp3_reply = _make_mp3_tone(freq_hz=520.0, duration_s=0.15, sample_rate=24000)
        stt_text = {"val": "hello paradox"}
        tts_fail = {"val": False}

        def _fake_transcribe(raw: bytes, *, stt_lang: str = "en-IN", suffix: str = ".wav"):
            return {"ok": True, "text": stt_text["val"], "language": "en"}

        async def _fake_turn(text: str, **kwargs):
            return {"language": "english", "assistant_message": {"content": "Hello back!", "language": "english"}}

        async def _fake_tts(text: str, **kwargs):
            if tts_fail["val"]:
                raise RuntimeError("TTS offline")
            return mp3_reply

        monkeypatch.setattr(stt, "transcribe_bytes", _fake_transcribe)
        monkeypatch.setattr(convo, "process_turn", _fake_turn)
        monkeypatch.setattr(tts, "synthesize_mp3", _fake_tts)

        s_cipher, c_cipher = _make_cipher_pair("win-v", "sid-v")
        ws = _FakeWS()
        sess = nb.register_session("win-v", "sid-v", s_cipher, ws)
        nb.set_target("win-v")

        def _drain_client_frames() -> list[tuple[int, Any]]:
            out = []
            while ws.sent:
                pkt = ws.sent.pop(0)
                k, _seq, pt = c_cipher.decrypt(pkt)
                if k == MSG_JSON:
                    out.append((k, json.loads(pt.decode())))
                elif k == MSG_AUDIO:
                    out.append((k, decode_audio_payload(pt)))
            return out

        # 1. Happy voice turn -> voice_transcript + chat_reply + MSG_AUDIO WAV reply
        in_pkt = c_cipher.encrypt(MSG_AUDIO, encode_audio_payload({"format": "wav", "lang": "en-IN"}, b"wav-in"))
        await nb.handle_encrypted_packet(sess, in_pkt)
        await asyncio.gather(*list(sess._audio_tasks), return_exceptions=True)

        frames = _drain_client_frames()
        json_msgs = [p for k, p in frames if k == MSG_JSON]
        audio_msgs = [p for k, p in frames if k == MSG_AUDIO]
        assert any(m["type"] == "voice_transcript" and m["text"] == "hello paradox" and m["stopped"] is False for m in json_msgs)
        assert any(m["type"] == "chat_reply" and m["text"] == "Hello back!" for m in json_msgs)
        assert len(audio_msgs) == 1
        ameta, abytes = audio_msgs[0]
        assert ameta["format"] == "wav" and ameta["sample_rate"] == 16000 and ameta["channels"] == 1
        assert abytes[:4] == b"RIFF"
        assert sess.stats["audio_tx"] == 1

        # 2. Stop phrase triggers voice_transcript(stopped=True) + barge_in(reason="voice_stop"), NO chat_reply
        stt_text["val"] = "stop"
        await nb.handle_encrypted_packet(sess, c_cipher.encrypt(MSG_AUDIO, encode_audio_payload({"format": "wav"}, b"wav-stop")))
        await asyncio.gather(*list(sess._audio_tasks), return_exceptions=True)
        stop_frames = _drain_client_frames()
        stop_json = [p for k, p in stop_frames if k == MSG_JSON]
        assert any(m["type"] == "voice_transcript" and m["stopped"] is True for m in stop_json)
        assert any(m["type"] == "barge_in" and m["reason"] == "voice_stop" for m in stop_json)
        assert not any(m["type"] == "chat_reply" for m in stop_json)

        # 3. TTS error still delivers chat_reply cleanly
        stt_text["val"] = "status check"
        tts_fail["val"] = True
        await nb.handle_encrypted_packet(sess, c_cipher.encrypt(MSG_AUDIO, encode_audio_payload({"format": "wav"}, b"wav-err")))
        await asyncio.gather(*list(sess._audio_tasks), return_exceptions=True)
        err_frames = _drain_client_frames()
        err_json = [p for k, p in err_frames if k == MSG_JSON]
        assert any(m["type"] == "chat_reply" and m["text"] == "Hello back!" for m in err_json)
        assert not any(k == MSG_AUDIO for k, _ in err_frames)

    asyncio.run(_run())


def test_planner_prompt_guidance_rules() -> None:
    prompt = planner_instructions()
    assert "DRAG_MOUSE / DRAW_PATH" in prompt
    assert "NEVER use TYPE_TEXT to pretend to draw" in prompt
    assert "NEVER call BLENDER_LIVE/BLENDER_CREATE for 2D Paint" in prompt
    assert "OPEN_APP(app_name='chrome', target='https://...')" in prompt
    assert "SWITCH_WINDOW" in prompt
    assert "screen_changed is false" in prompt
    assert "WHATSAPP_SEND" in prompt
    assert "DRAG_MOUSE" in _SERIAL_TOOLS and "DRAW_PATH" in _SERIAL_TOOLS


def test_stt_hallucination_cleanup_and_quiet_mic_gain() -> None:
    import numpy as np
    from paradox.voice.stt import _clean_whisper_hallucinations, _normalize_quiet_pcm

    assert _clean_whisper_hallucinations("Open M.A.S.A.D.D.D.D.D.D.D.D.") == "Open M.A.S.A.D."
    assert _clean_whisper_hallucinations("hello hello hello hello hello hello") == "hello"
    assert _clean_whisper_hallucinations("open paint") == "open paint"

    silence = np.full(1600, 0.0005, dtype=np.float32)
    assert np.allclose(_normalize_quiet_pcm(silence), silence)

    quiet = np.full(1600, 0.02, dtype=np.float32)
    boosted = _normalize_quiet_pcm(quiet)
    assert float(np.max(np.abs(boosted))) > float(np.max(np.abs(quiet))) * 5.0


def test_tool_shortlist_picks_draw_tools_not_blender() -> None:
    from paradox.tools.base import ToolRegistry, ToolResult, ToolSpec

    reg = ToolRegistry()

    def _noop() -> ToolResult:
        return ToolResult(ok=True, tool="NOOP", summary="ok")

    for name, cat, desc in (
        ("OPEN_APP", "app", "Open desktop app"),
        ("DRAG_MOUSE", "input", "Drag mouse on canvas"),
        ("DRAW_PATH", "input", "Draw path strokes on Paint canvas"),
        ("CLICK_SCREEN", "input", "Click on screen"),
        ("SWITCH_WINDOW", "app", "Focus window"),
        ("BLENDER_LIVE", "blender", "Send live 3D edits to Blender GUI"),
    ):
        reg.register(ToolSpec(name=name, category=cat, description=desc, parameters={}, handler=_noop))

    selected = {s.name for s in reg._select_specs("open ms paint and draw a house", max_tools=5)}
    assert {"OPEN_APP", "DRAG_MOUSE", "DRAW_PATH", "SWITCH_WINDOW"}.issubset(selected)
    assert "BLENDER_LIVE" not in selected


def test_parse_plan_repairs_missing_args_closing_brace() -> None:
    from paradox.planner.engine import parse_plan_from_response

    # Exact malformed shapes emitted by Gemini in convo rows [39] and [41]
    broken_39 = (
        "```paradox-plan\n"
        '{"mode": "plan", "goal": "Open MS Paint and draw a simple house", "steps": ['
        '{"tool": "OPEN_APP", "args": {"app_name": "mspaint"}, "reason": "open"},'
        '{"tool": "DRAW_PATH", "args": {"points": [[400, 380], [600, 380]], "label": "house", "reason": "draw"}}'
        "\n```"
    )
    broken_41 = (
        "```paradox-plan\n"
        '{"mode": "plan", "goal": "Draw house", "steps": ['
        '{"tool": "SWITCH_WINDOW", "args": {"title_query": "Paint"}, "reason": "focus"},'
        '{"tool": "DRAW_PATH", "args": {"points": [[400, 400], [600, 400]], "label": "house_outline", "reason": "outline"}]}'
        "\n```"
    )
    p39 = parse_plan_from_response(broken_39)
    assert p39 is not None and len(p39["steps"]) == 2
    assert p39["steps"][1]["tool"] == "DRAW_PATH"
    assert "reason" not in p39["steps"][1]["args"]
    assert p39["steps"][1]["reason"] == "draw"

    p41 = parse_plan_from_response(broken_41)
    assert p41 is not None and len(p41["steps"]) == 2
    assert p41["steps"][1]["tool"] == "DRAW_PATH"
    assert "reason" not in p41["steps"][1]["args"]
    assert p41["steps"][1]["reason"] == "outline"
