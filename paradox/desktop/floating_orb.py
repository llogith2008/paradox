#!/usr/bin/env python3
"""PARADOX 60 FPS GPU Floating Liquid Orb (PyQt6 + QML) with WebSocket sync."""

from __future__ import annotations

import base64
import http.client
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from PyQt6.QtCore import QObject, QTimer, QUrl, pyqtProperty, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QGuiApplication
from PyQt6.QtQml import QQmlApplicationEngine

BASE_URL = os.environ.get("PARADOX_URL", "http://127.0.0.1:8765").rstrip("/")
API_TOKEN = os.environ.get("PARADOX_API_TOKEN", "").strip()
HOST = "127.0.0.1"
PORT = int(BASE_URL.rsplit(":", 1)[-1]) if ":" in BASE_URL.rsplit("/", 1)[-1] else 8765


def _auth_headers(extra: dict | None = None) -> dict[str, str]:
    headers = dict(extra or {})
    if API_TOKEN:
        headers["Authorization"] = f"Bearer {API_TOKEN}"
    return headers


def _http_json(path: str, method: str = "GET", body: dict | None = None, timeout: float = 4.0) -> dict:
    data = json.dumps(body).encode("utf-8") if body is not None else (b"{}" if method == "POST" else None)
    headers = _auth_headers({"Content-Type": "application/json"} if body is not None else {})
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


class OrbBackend(QObject):
    """Bridge between QML 60 FPS Liquid Orb UI and PARADOX HTTP/WebSocket backend."""

    stateChanged = pyqtSignal()
    uiChanged = pyqtSignal()
    chatChanged = pyqtSignal()
    visibilityRequested = pyqtSignal(bool)

    def __init__(self, app: QGuiApplication) -> None:
        super().__init__()
        self._app = app
        self._mode = "idle"
        self._online = False
        self._title = "PARADOX"
        self._caption = "Tap orb to speak"
        self._confirm_text = ""
        self._expanded = False
        self._chat_open = False
        self._chat_messages: list[dict[str, str]] = []
        self._running = True
        self._rec_proc: subprocess.Popen | None = None
        self._play_proc: subprocess.Popen | None = None

        self._collapse_timer = QTimer(self)
        self._collapse_timer.setSingleShot(True)
        self._collapse_timer.timeout.connect(self._auto_collapse)

        self._health_timer = QTimer(self)
        self._health_timer.timeout.connect(self._poll_health)
        self._health_timer.start(5000)
        self._poll_health()

        threading.Thread(target=self._ws_loop, daemon=True).start()

    @pyqtProperty(str, notify=stateChanged)
    def mode(self) -> str:
        return self._mode

    @pyqtProperty(bool, notify=stateChanged)
    def online(self) -> bool:
        return self._online

    @pyqtProperty(str, notify=uiChanged)
    def title(self) -> str:
        return self._title

    @pyqtProperty(str, notify=uiChanged)
    def caption(self) -> str:
        return self._caption

    @pyqtProperty(str, notify=uiChanged)
    def confirmText(self) -> str:
        return self._confirm_text

    @pyqtProperty(bool, notify=uiChanged)
    def expanded(self) -> bool:
        return self._expanded

    @pyqtProperty("QVariantList", notify=chatChanged)
    def chatMessages(self) -> list[dict[str, str]]:
        return self._chat_messages

    @pyqtSlot(bool)
    def setChatOpen(self, val: bool) -> None:
        if self._chat_open != val:
            self._chat_open = val
            if val:
                self._collapse_timer.stop()
                self.setExpanded(True)
                if not self._chat_messages:
                    self.loadHistory()
            elif self._rec_proc is None and self._play_proc is None and not self._confirm_text:
                self._schedule_collapse(2000)

    @pyqtSlot()
    def loadHistory(self) -> None:
        def _w() -> None:
            try:
                res = _http_json("/api/history?limit=25", "GET", timeout=3.0)
                msgs = [
                    {"role": str(m.get("role") or "assistant"), "content": str(m.get("content") or "")}
                    for m in (res.get("messages") or [])
                    if str(m.get("content") or "").strip()
                ]
                def _apply() -> None:
                    self._chat_messages = msgs[-40:]
                    self.chatChanged.emit()
                QTimer.singleShot(0, _apply)
            except Exception:
                pass

        threading.Thread(target=_w, daemon=True).start()

    def _set_status(self, *, mode: str | None = None, title: str | None = None, caption: str | None = None) -> None:
        changed_state = False
        changed_ui = False
        if mode is not None and mode != self._mode:
            self._mode = mode
            changed_state = True
        if title is not None and title != self._title:
            self._title = title
            changed_ui = True
        if caption is not None and caption != self._caption:
            self._caption = caption
            changed_ui = True
        if changed_state:
            self.stateChanged.emit()
        if changed_ui:
            self.uiChanged.emit()

    @pyqtSlot(bool)
    def setExpanded(self, val: bool) -> None:
        if self._expanded != val:
            self._expanded = val
            self.uiChanged.emit()

    def _auto_collapse(self) -> None:
        if self._rec_proc is None and self._play_proc is None and not self._confirm_text and not self._chat_open:
            self.setExpanded(False)
            self._set_status(mode="idle", title="PARADOX", caption="Tap orb to speak")

    def _schedule_collapse(self, ms: int = 3600) -> None:
        QTimer.singleShot(0, lambda: self._collapse_timer.start(ms))

    @pyqtSlot()
    def toggleMic(self) -> None:
        if self._play_proc is not None and self._play_proc.poll() is None:
            self.stopAll()
            return
        if self._rec_proc is not None and self._rec_proc.poll() is None:
            try:
                self._rec_proc.terminate()
            except Exception:
                pass
            return

        rec_bin = shutil.which("pw-record") or shutil.which("arecord")
        if not rec_bin:
            self.setExpanded(True)
            self._set_status(mode="listening", title="PARADOX · Voice", caption="Listening in HUD...")
            threading.Thread(target=lambda: _http_json("/api/hotkey/trigger", "POST"), daemon=True).start()
            return

        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            wav_path = tmp.name
        cmd = (
            [rec_bin, "--rate", "16000", "--channels", "1", wav_path]
            if "pw-record" in rec_bin
            else [rec_bin, "-f", "S16_LE", "-r", "16000", "-c", "1", wav_path]
        )
        self._rec_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self._collapse_timer.stop()
        self.setExpanded(True)
        self._set_status(mode="listening", title="PARADOX · Listening", caption="Tap orb again to send")

        def _wait_and_stt() -> None:
            assert self._rec_proc is not None
            try:
                self._rec_proc.wait(timeout=18)
            except Exception:
                try:
                    self._rec_proc.terminate()
                except Exception:
                    pass
            self._rec_proc = None
            try:
                audio_bytes = Path(wav_path).read_bytes()
            except Exception:
                audio_bytes = b""
            finally:
                try:
                    os.unlink(wav_path)
                except Exception:
                    pass

            if len(audio_bytes) < 512:
                QTimer.singleShot(0, lambda: self._set_status(mode="idle", title="PARADOX", caption="No speech detected"))
                self._schedule_collapse(1800)
                return

            try:
                boundary = f"paradoxorb{int(time.time() * 1000)}"
                body = (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="audio"; filename="orb.wav"\r\n'
                    f"Content-Type: audio/wav\r\n\r\n"
                ).encode("utf-8") + audio_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")
                hdrs = _auth_headers({"Content-Type": f"multipart/form-data; boundary={boundary}"})
                req = urllib.request.Request(f"{BASE_URL}/api/voice/stt", data=body, headers=hdrs, method="POST")
                with urllib.request.urlopen(req, timeout=25.0) as r:
                    stt_res = json.loads(r.read().decode("utf-8"))
                txt = (stt_res.get("text") or "").strip()
                if txt:
                    QTimer.singleShot(0, lambda: self.sendPrompt(txt))
                else:
                    QTimer.singleShot(0, lambda: self._set_status(mode="idle", title="PARADOX", caption="Could not hear clearly"))
                    self._schedule_collapse(2000)
            except Exception as exc:
                err_msg = str(exc)[:60]
                QTimer.singleShot(0, lambda m=err_msg: self._set_status(mode="idle", title="PARADOX", caption=m))
                self._schedule_collapse(2200)

        threading.Thread(target=_wait_and_stt, daemon=True).start()

    @pyqtSlot()
    def stopAll(self) -> None:
        if self._rec_proc is not None and self._rec_proc.poll() is None:
            try:
                self._rec_proc.terminate()
            except Exception:
                pass
        if self._play_proc is not None and self._play_proc.poll() is None:
            try:
                self._play_proc.terminate()
            except Exception:
                pass
        self._play_proc = None
        self._set_status(mode="idle", title="PARADOX", caption="Stopped")
        threading.Thread(target=lambda: _http_json("/api/voice/stop", "POST"), daemon=True).start()
        self._schedule_collapse(1500)

    @pyqtSlot()
    def circleSearch(self) -> None:
        self._set_status(mode="thinking", title="PARADOX · Circle Search", caption="Draw a circle around anything...")
        threading.Thread(target=lambda: _http_json("/api/vision/circle-overlay", "POST"), daemon=True).start()

    @pyqtSlot()
    def scanScreen(self) -> None:
        self.sendPrompt("Scan my screen and explain what is visible concisely.")

    @pyqtSlot()
    def openHud(self) -> None:
        tok_q = f"&token={API_TOKEN}" if API_TOKEN else ""
        subprocess.Popen(["xdg-open", f"{BASE_URL}/?v=23{tok_q}"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @pyqtSlot(str)
    def copyText(self, text: str) -> None:
        cb = self._app.clipboard()
        if cb is not None:
            cb.setText(text or "")

    @pyqtSlot(bool)
    def confirmDecision(self, approved: bool) -> None:
        self._confirm_text = ""
        self.uiChanged.emit()
        threading.Thread(
            target=lambda: _http_json("/api/tasks/confirm", "POST", {"approved": approved}, timeout=30.0),
            daemon=True,
        ).start()

    @pyqtSlot()
    def quitOrb(self) -> None:
        self._running = False
        self.stopAll()
        self._app.quit()

    def _play_mp3_bytes(self, mp3_bytes: bytes) -> None:
        player = shutil.which("gst-play-1.0") or shutil.which("ffplay") or shutil.which("mpg123")
        if not player or not mp3_bytes:
            return
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tmp:
            tmp.write(mp3_bytes)
            path = tmp.name
        try:
            cmd = (
                [player, "--no-interactive", path]
                if "gst-play" in player
                else ([player, "-nodisp", "-autoexit", path] if "ffplay" in player else [player, "-q", path])
            )
            self._play_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._play_proc.wait(timeout=30)
        except Exception:
            pass
        finally:
            self._play_proc = None
            try:
                os.unlink(path)
            except Exception:
                pass

    @pyqtSlot(str)
    def sendPrompt(self, prompt: str) -> None:
        self._collapse_timer.stop()
        self.setExpanded(True)
        self._set_status(mode="thinking", title="PARADOX · Thinking", caption=prompt[:55])
        self._chat_messages = (self._chat_messages + [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": "..."},
        ])[-40:]
        self.chatChanged.emit()

        def _update_last_assistant(text: str) -> None:
            if self._chat_messages and self._chat_messages[-1].get("role") == "assistant":
                self._chat_messages[-1] = {"role": "assistant", "content": text}
                self.chatChanged.emit()

        def _worker() -> None:
            conn = None
            try:
                conn = http.client.HTTPConnection(HOST, PORT, timeout=60.0)
                conn.request(
                    "POST",
                    "/api/chat/stream",
                    body=json.dumps({"message": prompt, "source": "text"}).encode("utf-8"),
                    headers=_auth_headers({"Content-Type": "application/json"}),
                )
                resp = conn.getresponse()
                buf = ""
                audio_chunks: list[bytes] = []
                while True:
                    line = resp.readline()
                    if not line:
                        break
                    txt_line = line.decode("utf-8", errors="replace").strip()
                    if not txt_line:
                        continue
                    evt = json.loads(txt_line)
                    etype = evt.get("type")
                    if etype == "delta":
                        buf += str(evt.get("delta") or "")
                        short = buf.replace("\n", " ")[-68:]
                        QTimer.singleShot(0, lambda s=short, b=buf: (
                            self._set_status(mode="speaking", title="PARADOX · Replying", caption=s),
                            _update_last_assistant(b),
                        ))
                    elif etype == "tts_chunk":
                        b64 = evt.get("audio_base64")
                        if b64:
                            audio_chunks.append(base64.b64decode(b64))
                    elif etype == "done":
                        full_text = str((evt.get("assistant_message") or {}).get("content") or buf or "Done.")
                        final = full_text.replace("\n", " ")[:68]
                        QTimer.singleShot(0, lambda f=final, ft=full_text: (
                            self._set_status(mode="speaking", title="PARADOX", caption=f),
                            _update_last_assistant(ft),
                        ))
                    elif etype == "error":
                        err = str(evt.get("detail") or "Error")[:60]
                        QTimer.singleShot(0, lambda e=err: (
                            self._set_status(mode="idle", title="PARADOX", caption=e),
                            _update_last_assistant(f"Error: {e}"),
                        ))
                for chunk in audio_chunks:
                    self._play_mp3_bytes(chunk)
            except Exception as exc:
                err = str(exc)[:60]
                QTimer.singleShot(0, lambda e=err: (
                    self._set_status(mode="idle", title="PARADOX", caption=e),
                    _update_last_assistant(f"Error: {e}"),
                ))
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                QTimer.singleShot(0, lambda: self._set_status(mode="idle"))
                self._schedule_collapse(3800)

        threading.Thread(target=_worker, daemon=True).start()

    def _poll_health(self) -> None:
        def _w() -> None:
            try:
                _http_json("/api/health", "GET", timeout=2.5)
                if not self._online:
                    self._online = True
                    QTimer.singleShot(0, self.stateChanged.emit)
            except Exception:
                if self._online:
                    self._online = False
                    QTimer.singleShot(0, self.stateChanged.emit)

        threading.Thread(target=_w, daemon=True).start()

    def _ws_loop(self) -> None:
        while self._running:
            sock = None
            try:
                sock = socket.create_connection((HOST, PORT), timeout=10.0)
                key = base64.b64encode(os.urandom(16)).decode("ascii")
                auth_line = f"Authorization: Bearer {API_TOKEN}\r\n" if API_TOKEN else ""
                req = (
                    f"GET /ws HTTP/1.1\r\n"
                    f"Host: {HOST}:{PORT}\r\n"
                    f"{auth_line}"
                    f"Upgrade: websocket\r\n"
                    f"Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Key: {key}\r\n"
                    f"Sec-WebSocket-Version: 13\r\n\r\n"
                ).encode("ascii")
                sock.sendall(req)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    chunk = sock.recv(4096)
                    if not chunk:
                        raise ConnectionError("WS closed")
                    buf += chunk
                sock.settimeout(None)
                extra = buf.split(b"\r\n\r\n", 1)[1]

                def _recv_exact(n: int, _sock=sock) -> bytes:
                    nonlocal extra
                    while len(extra) < n:
                        c = _sock.recv(4096)
                        if not c:
                            raise ConnectionError("WS closed")
                        extra += c
                    out, extra = extra[:n], extra[n:]
                    return out

                while self._running:
                    hdr = _recv_exact(2)
                    opcode = hdr[0] & 0x0F
                    masked = (hdr[1] & 0x80) != 0
                    length = hdr[1] & 0x7F
                    if length == 126:
                        length = struct.unpack("!H", _recv_exact(2))[0]
                    elif length == 127:
                        length = struct.unpack("!Q", _recv_exact(8))[0]
                    mask_key = _recv_exact(4) if masked else b""
                    payload = bytearray(_recv_exact(length))
                    if masked:
                        for i in range(length):
                            payload[i] ^= mask_key[i % 4]
                    if opcode == 0x8:
                        break
                    if opcode == 0x9:
                        pmask = os.urandom(4)
                        pbody = bytearray(payload)
                        for i in range(len(pbody)):
                            pbody[i] ^= pmask[i % 4]
                        sock.sendall(bytes([0x8A, 0x80 | len(pbody)]) + pmask + bytes(pbody))
                        continue
                    if opcode == 0x1:
                        msg = json.loads(payload.decode("utf-8"))
                        QTimer.singleShot(0, lambda m=msg: self._handle_ws_event(m))
            except Exception:
                time.sleep(2.5)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass

    def _handle_ws_event(self, msg: dict) -> None:
        ev = msg.get("event")
        data = msg.get("data") or {}
        if ev == "state":
            st = str(data.get("state") or "idle").lower()
            self._online = True
            if st in {"listening", "thinking", "speaking"}:
                self.setExpanded(True)
                self._set_status(mode=st, title=f"PARADOX · {st.capitalize()}")
            else:
                self._set_status(mode="idle")
                self._schedule_collapse(3200)
        elif ev == "dock_visibility":
            self.visibilityRequested.emit(bool(data.get("visible", True)))
        elif ev == "confirmation_required":
            self._confirm_text = str(data.get("prompt") or "Confirm action?")
            self.setExpanded(True)
            self.uiChanged.emit()


def main() -> None:
    app = QGuiApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)
    engine = QQmlApplicationEngine()
    backend = OrbBackend(app)
    engine.rootContext().setContextProperty("backend", backend)
    qml_path = Path(__file__).resolve().parent / "floating_orb.qml"
    engine.load(QUrl.fromLocalFile(str(qml_path)))
    if not engine.rootObjects():
        sys.exit(1)
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
