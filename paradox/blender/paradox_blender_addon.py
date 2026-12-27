"""Blender add-on enabling PARADOX to edit models inside a live open Blender window."""

bl_info = {
    "name": "PARADOX Live 3D Bridge",
    "author": "PARADOX Linux Assistant",
    "version": (1, 0, 0),
    "blender": (4, 0, 0),
    "location": "View3D > Sidebar > PARADOX",
    "description": "Local TCP bridge on 127.0.0.1:9876 for live PARADOX 3D modeling commands.",
    "category": "3D View",
}

import json
import queue
import socket
import threading
import traceback

import bpy

_CMD_QUEUE: "queue.Queue[tuple[str, queue.Queue]]" = queue.Queue()
_SERVER_THREAD = None
_SERVER_SOCK = None
_RUNNING = False


def _exec_in_blender(code: str) -> dict:
    env = {"bpy": bpy}
    try:
        import bmesh  # type: ignore
        import mathutils  # type: ignore

        env["bmesh"] = bmesh
        env["mathutils"] = mathutils
    except Exception:
        pass
    try:
        exec(compile(code, "<paradox_live>", "exec"), env, env)
        objs = [obj.name for obj in bpy.context.scene.objects]
        return {"ok": True, "objects": objs[:30], "count": len(objs)}
    except Exception as exc:
        return {"ok": False, "error": str(exc), "traceback": traceback.format_exc()[-600:]}


def _pump_queue():
    while not _CMD_QUEUE.empty():
        code, reply_q = _CMD_QUEUE.get_nowait()
        reply_q.put(_exec_in_blender(code))
    return 0.15 if _RUNNING else None


def _serve(host: str = "127.0.0.1", port: int = 9876):
    global _SERVER_SOCK
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((host, port))
    srv.listen(4)
    srv.settimeout(0.5)
    _SERVER_SOCK = srv
    while _RUNNING:
        try:
            conn, _ = srv.accept()
        except socket.timeout:
            continue
        except OSError:
            break
        with conn:
            try:
                chunks = []
                while True:
                    part = conn.recv(65536)
                    if not part:
                        break
                    chunks.append(part)
                    if b"\n" in part:
                        break
                raw = b"".join(chunks).decode("utf-8").strip()
                payload = json.loads(raw)
                code = str(payload.get("code") or "")
                if payload.get("op") == "scene_info" or code.strip() == "__SCENE_INFO__":
                    code = "pass"
                reply_q: "queue.Queue[dict]" = queue.Queue()
                _CMD_QUEUE.put((code, reply_q))
                res = reply_q.get(timeout=15)
                conn.sendall((json.dumps(res) + "\n").encode("utf-8"))
            except Exception as exc:
                conn.sendall((json.dumps({"ok": False, "error": str(exc)}) + "\n").encode("utf-8"))
    try:
        srv.close()
    except Exception:
        pass


def register():
    global _RUNNING, _SERVER_THREAD
    if _RUNNING:
        return
    _RUNNING = True
    bpy.app.timers.register(_pump_queue, persistent=True)
    _SERVER_THREAD = threading.Thread(target=_serve, daemon=True)
    _SERVER_THREAD.start()


def unregister():
    global _RUNNING
    _RUNNING = False
    if _SERVER_SOCK is not None:
        try:
            _SERVER_SOCK.close()
        except Exception:
            pass
