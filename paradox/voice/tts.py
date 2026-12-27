"""Natural Text-to-Speech engine using edge-tts with offline Linux fallback."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shlex
import shutil
import subprocess
from pathlib import Path
from typing import Any

import edge_tts
import aiohttp
import httpx

from paradox.config import AUDIO_CACHE_DIR, VoiceSettings

logger = logging.getLogger(__name__)

VOICE_CATALOG: list[dict[str, str]] = [
    {"id": "en-GB-RyanNeural", "label": "Ryan (British Male · Classic PARADOX)", "lang": "english"},
    {"id": "en-US-AndrewNeural", "label": "Andrew (US Male · Warm)", "lang": "english"},
    {"id": "en-US-AriaNeural", "label": "Aria (US Female · Clear)", "lang": "english"},
    {"id": "en-IN-PrabhatNeural", "label": "Prabhat (Indian English / Tanglish Male)", "lang": "tanglish"},
    {"id": "en-IN-NeerjaNeural", "label": "Neerja (Indian English / Tanglish Female)", "lang": "tanglish"},
    {"id": "ta-IN-ValluvarNeural", "label": "Valluvar (Tamil Male)", "lang": "tamil"},
    {"id": "ta-IN-PallaviNeural", "label": "Pallavi (Tamil Female)", "lang": "tamil"},
]

_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\([^)]+\)")
_MD_SYMBOLS_RE = re.compile(r"[*_~#>]+")
_MULTI_SPACE_RE = re.compile(r"\s+")


def clean_text_for_speech(text: str) -> str:
    """Strip markdown and code fences so spoken output sounds natural."""
    cleaned = _CODE_BLOCK_RE.sub(" I've included the code on screen. ", text)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _MD_SYMBOLS_RE.sub(" ", cleaned)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned).strip()
    return cleaned


def rate_float_to_edge_str(rate: float) -> str:
    """Convert multiplier (0.75..1.50) into edge-tts percentage string like '+5%'."""
    clamped = max(0.6, min(1.8, float(rate)))
    pct = round((clamped - 1.0) * 100)
    return f"{pct:+d}%"


class TTSEngine:
    """Synthesizes speech audio with caching and offline fallback."""

    def __init__(self, cache_dir: Path = AUDIO_CACHE_DIR) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._active_proc: subprocess.Popen[bytes] | None = None
        self._connector: aiohttp.TCPConnector | None = None
        self._cartesia_client: httpx.AsyncClient | None = None

    def _get_connector(self) -> aiohttp.TCPConnector:
        if self._connector is None or self._connector.closed:
            self._connector = aiohttp.TCPConnector(
                limit=10,
                ttl_dns_cache=300,
                keepalive_timeout=60,
            )
        return self._connector

    def pick_voice(self, language: str, voice_settings: VoiceSettings) -> str:
        """Select the configured voice matching the detected language style."""
        if language == "tamil":
            return voice_settings.voice_ta
        if language == "tanglish":
            return voice_settings.voice_tanglish
        return voice_settings.voice_en

    async def synthesize_mp3(
        self,
        text: str,
        *,
        language: str,
        voice_settings: VoiceSettings,
        voice_override: str | None = None,
        rate_override: float | None = None,
    ) -> bytes:
        """Synthesize text to MP3 bytes via edge-tts."""
        spoken = clean_text_for_speech(text)
        if not spoken:
            return b""

        voice = (voice_override or "").strip() or self.pick_voice(language, voice_settings)
        rate_val = voice_settings.speech_rate if rate_override is None else rate_override
        rate_str = rate_float_to_edge_str(rate_val)
        digest = hashlib.sha256(f"{voice}|{rate_str}|{spoken}".encode("utf-8")).hexdigest()[:24]
        cache_file = self.cache_dir / f"{digest}.mp3"

        if await asyncio.to_thread(lambda: cache_file.exists() and cache_file.stat().st_size > 0):
            def _read_cached() -> bytes:
                try:
                    cache_file.touch()
                except Exception:
                    pass
                return cache_file.read_bytes()

            return await asyncio.to_thread(_read_cached)

        audio_bytes = b""
        cartesia_key = os.environ.get("CARTESIA_API_KEY", "").strip()
        if cartesia_key and language != "tamil":
            try:
                if self._cartesia_client is None or self._cartesia_client.is_closed:
                    self._cartesia_client = httpx.AsyncClient(
                        timeout=httpx.Timeout(connect=2.5, read=12.0, write=3.0, pool=2.5),
                        limits=httpx.Limits(max_keepalive_connections=8, keepalive_expiry=60.0),
                    )
                resp = await self._cartesia_client.post(
                    "https://api.cartesia.ai/tts/bytes",
                    headers={
                        "X-API-Key": cartesia_key,
                        "Cartesia-Version": "2024-06-10",
                        "Content-Type": "application/json",
                    },
                    json={
                        "model_id": "sonic-2",
                        "transcript": spoken,
                        "voice": {"mode": "id", "id": "a0e99841-438c-4a64-b679-ae501e7d6091"},
                        "output_format": {"container": "mp3", "bit_rate": 128000, "sample_rate": 24000},
                        "language": "en",
                    },
                )
                if resp.status_code == 200 and len(resp.content) > 256:
                    audio_bytes = resp.content
            except Exception:
                audio_bytes = b""

        if not audio_bytes:
            communicate = edge_tts.Communicate(
                spoken,
                voice=voice,
                rate=rate_str,
                connector=self._get_connector(),
            )
            chunks: list[bytes] = []
            async for chunk in communicate.stream():
                if chunk["type"] == "audio":
                    chunks.append(chunk["data"])
            audio_bytes = b"".join(chunks)
        if audio_bytes:
            self._write_count = getattr(self, "_write_count", 0) + 1
            should_prune = self._write_count % 12 == 0

            def _write_and_maybe_prune() -> None:
                cache_file.write_bytes(audio_bytes)
                if should_prune:
                    self._prune_cache()

            await asyncio.to_thread(_write_and_maybe_prune)
        return audio_bytes

    def _prune_cache(self, max_bytes: int = 200 * 1024 * 1024) -> None:
        """Keep TTS audio cache under max_bytes via oldest-mtime eviction."""
        try:
            files = sorted(self.cache_dir.glob("*.mp3"), key=lambda p: p.stat().st_mtime)
            total = sum(f.stat().st_size for f in files)
            for f in files:
                if total <= max_bytes:
                    break
                sz = f.stat().st_size
                f.unlink(missing_ok=True)
                total -= sz
        except Exception:
            pass

    def speak_offline_linux(self, text: str, speed: float = 1.0) -> bool:
        """Fallback local Linux speech synthesis using piper, spd-say, or espeak-ng."""
        self.stop_offline()
        spoken = clean_text_for_speech(text)
        if not spoken:
            return False

        piper = shutil.which("piper")
        piper_model = os.environ.get("PARADOX_PIPER_MODEL", "").strip()
        aplay = shutil.which("paplay") or shutil.which("aplay")
        if piper and piper_model and Path(piper_model).is_file() and aplay:
            cmd = f"printf %s {shlex.quote(spoken)} | {shlex.quote(piper)} --model {shlex.quote(piper_model)} --output-raw | {shlex.quote(aplay)} -r 22050 -f S16_LE -t raw -"
            self._active_proc = subprocess.Popen(["bash", "-c", cmd], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return True

        spd = shutil.which("spd-say")
        if spd:
            rate_arg = str(max(-100, min(100, round((speed - 1.0) * 100))))
            self._active_proc = subprocess.Popen([spd, "-r", rate_arg, spoken])
            return True

        espeak = shutil.which("espeak-ng") or shutil.which("espeak")
        if espeak:
            wpm = str(max(110, min(260, round(165 * speed))))
            self._active_proc = subprocess.Popen([espeak, "-s", wpm, spoken])
            return True

        logger.warning("No offline Linux TTS binary found (piper / spd-say / espeak-ng).")
        return False

    def stop_offline(self) -> None:
        """Immediately stop any running offline Linux TTS process."""
        if self._active_proc is not None:
            if self._active_proc.poll() is None:
                self._active_proc.terminate()
            self._active_proc = None
            spd = shutil.which("spd-say")
            if spd:
                subprocess.run([spd, "-S"], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    @staticmethod
    def catalog() -> list[dict[str, Any]]:
        return list(VOICE_CATALOG)
