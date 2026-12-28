"""Decoupled full-duplex Perception / Action runtime with instant barge-in.

Adapts MiniSkydive's decoupled architecture to PARADOX:
- PerceptionLoop continuously watches screen deltas (FrameDeltaStream) and
  records folded digests into ObservationSpine without blocking action dispatch.
- ActionQueue executes System-1 reflex steps asynchronously while perception runs.
- barge_in() interrupts active speech, tasks, and queued actions in <150 ms.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from collections.abc import Awaitable, Callable
from typing import Any

from paradox.memory.folding import ObservationSpine
from paradox.vision.frame_delta import FrameDeltaStream

InterruptHook = Callable[[str], Awaitable[None] | None]
EventCallback = Callable[[str, dict[str, Any]], Awaitable[None]]


class DuplexRuntime:
    """Coordinates continuous perception, fast action dispatch, and instant barge-in."""

    def __init__(
        self,
        *,
        delta_stream: FrameDeltaStream | None = None,
        spine: ObservationSpine | None = None,
        on_event: EventCallback | None = None,
    ) -> None:
        self.delta_stream = delta_stream or FrameDeltaStream()
        self.spine = spine or ObservationSpine()
        self._on_event = on_event

        self._perception_task: asyncio.Task[None] | None = None
        self._action_task: asyncio.Task[None] | None = None
        self._action_queue: asyncio.Queue[tuple[str, Callable[[], Awaitable[Any]]]] = asyncio.Queue()
        self._running = False
        self._fps = 4.0
        self._interrupt_event = asyncio.Event()
        self._interrupt_hooks: list[InterruptHook] = []

        self._frames_ingested = 0
        self._actions_executed = 0
        self._actions_cancelled = 0
        self._barge_in_count = 0
        self._last_barge_in_ms: float = 0.0
        self._last_barge_in_reason: str = ""
        self._last_delta: dict[str, Any] | None = None
        self._recent_actions: deque[dict[str, Any]] = deque(maxlen=20)

    def register_interrupt_hook(self, hook: InterruptHook) -> None:
        self._interrupt_hooks.append(hook)

    @property
    def is_running(self) -> bool:
        return self._running and self._perception_task is not None and not self._perception_task.done()

    async def _emit(self, event: str, payload: dict[str, Any]) -> None:
        if self._on_event is not None:
            try:
                await self._on_event(event, payload)
            except Exception:
                pass

    def ingest_frame(self, image_bytes: bytes, *, ocr_digest: str = "") -> dict[str, Any]:
        """Process a raw JPEG/PNG frame through FrameDeltaStream and ObservationSpine."""
        delta = self.delta_stream.ingest(image_bytes)
        self._frames_ingested += 1
        d = delta.to_dict()
        d["delta_t_ms"] = self.delta_stream.elapsed_since_last_action_ms()
        self._last_delta = d
        if not delta.skipped:
            self.spine.record(
                dhash=delta.dhash,
                change_ratio=delta.change_ratio,
                roi_box=delta.roi_box,
                ocr_digest=ocr_digest,
                reason=delta.reason,
            )
        return d

    async def start(
        self,
        capture_fn: Callable[[], bytes | None],
        *,
        fps: float = 4.0,
    ) -> dict[str, Any]:
        """Start decoupled PerceptionLoop and System-1 ActionLoop."""
        self._fps = max(0.5, min(12.0, float(fps)))
        if self.is_running:
            return self.status()

        self._running = True
        self._interrupt_event.clear()
        interval = 1.0 / self._fps

        async def _perception_loop() -> None:
            while self._running:
                t0 = time.monotonic()
                try:
                    raw = await asyncio.to_thread(capture_fn)
                    if raw:
                        info = self.ingest_frame(raw)
                        if not info.get("skipped"):
                            await self._emit("duplex_delta", info)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    pass
                elapsed = time.monotonic() - t0
                wait_s = max(0.02, interval - elapsed)
                await asyncio.sleep(wait_s)

        async def _action_loop() -> None:
            while self._running:
                try:
                    label, fn = await asyncio.wait_for(self._action_queue.get(), timeout=0.5)
                except asyncio.TimeoutError:
                    continue
                except asyncio.CancelledError:
                    raise
                if self._interrupt_event.is_set():
                    self._actions_cancelled += 1
                    self._action_queue.task_done()
                    continue
                t0 = time.perf_counter()
                ok = True
                err = ""
                try:
                    await fn()
                    self.delta_stream.record_action_ts()
                    self._actions_executed += 1
                except asyncio.CancelledError:
                    ok = False
                    err = "cancelled"
                    self._actions_cancelled += 1
                except Exception as exc:
                    ok = False
                    err = str(exc)
                finally:
                    self._recent_actions.append(
                        {
                            "label": label,
                            "ok": ok,
                            "error": err,
                            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
                        }
                    )
                    self._action_queue.task_done()

        self._perception_task = asyncio.create_task(_perception_loop())
        self._action_task = asyncio.create_task(_action_loop())
        st = self.status()
        await self._emit("duplex_status", st)
        return st

    async def stop(self) -> dict[str, Any]:
        """Stop perception and action loops cleanly."""
        self._running = False
        for task in (self._perception_task, self._action_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._perception_task = None
        self._action_task = None
        st = self.status()
        await self._emit("duplex_status", st)
        return st

    async def enqueue_action(self, label: str, coro_fn: Callable[[], Awaitable[Any]]) -> int:
        """Queue a non-blocking System-1 reflex action and return current queue depth."""
        self._interrupt_event.clear()
        await self._action_queue.put((label, coro_fn))
        return self._action_queue.qsize()

    async def barge_in(self, reason: str = "user_interrupt") -> dict[str, Any]:
        """Immediately halt TTS, queued reflex actions, and registered active tasks."""
        t0 = time.perf_counter()
        self._interrupt_event.set()

        drained = 0
        while not self._action_queue.empty():
            try:
                self._action_queue.get_nowait()
                self._action_queue.task_done()
                drained += 1
                self._actions_cancelled += 1
            except asyncio.QueueEmpty:
                break

        hook_errors: list[str] = []
        for hook in self._interrupt_hooks:
            try:
                res = hook(reason)
                if asyncio.iscoroutine(res):
                    await asyncio.wait_for(res, timeout=0.12)
            except Exception as exc:
                hook_errors.append(str(exc))

        latency_ms = round((time.perf_counter() - t0) * 1000, 2)
        self._barge_in_count += 1
        self._last_barge_in_ms = latency_ms
        self._last_barge_in_reason = reason
        # Clear interrupt event after draining so subsequent turns can run
        self._interrupt_event.clear()

        payload = {
            "ok": True,
            "reason": reason,
            "drained_actions": drained,
            "barge_in_latency_ms": latency_ms,
            "hook_errors": hook_errors,
        }
        await self._emit("barge_in", payload)
        return payload

    def status(self) -> dict[str, Any]:
        return {
            "running": self.is_running,
            "fps": self._fps,
            "queue_depth": self._action_queue.qsize(),
            "frames_ingested": self._frames_ingested,
            "actions_executed": self._actions_executed,
            "actions_cancelled": self._actions_cancelled,
            "barge_in_count": self._barge_in_count,
            "last_barge_in_ms": self._last_barge_in_ms,
            "last_barge_in_reason": self._last_barge_in_reason,
            "last_delta": self._last_delta,
            "delta_stats": self.delta_stream.stats(),
            "spine_stats": self.spine.stats(),
            "recent_actions": list(self._recent_actions)[-6:],
        }
