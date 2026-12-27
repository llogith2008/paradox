"""YouTube search, transcript, Whisper fallback, and keyframe extraction."""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote_plus, urlparse

import httpx

from paradox.config import RESEARCH_IMAGES_DIR

_YT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")
_RECENCY_YT_RE = re.compile(
    r"\b(today|latest|recent|live|news|rasi\s*palan|rasipalan|horoscope|202[5-9]|203\d)\b|இன்று|ராசி",
    re.IGNORECASE,
)


def extract_youtube_video_id(url_or_id: str) -> str | None:
    """Extract the 11-character YouTube video ID from URL variants or bare ID."""
    raw = (url_or_id or "").strip()
    if not raw:
        return None
    if _YT_ID_RE.match(raw):
        return raw
    parsed = urlparse(raw)
    host = (parsed.netloc or "").lower()
    if "youtu.be" in host:
        seg = parsed.path.strip("/").split("/")[0]
        return seg if _YT_ID_RE.match(seg) else None
    if "youtube.com" in host:
        if parsed.path.startswith(("/shorts/", "/embed/", "/live/")):
            parts = [p for p in parsed.path.split("/") if p]
            if len(parts) >= 2 and _YT_ID_RE.match(parts[1]):
                return parts[1]
        vid = (parse_qs(parsed.query).get("v") or [""])[0]
        return vid if _YT_ID_RE.match(vid) else None
    return None


def _search_youtube_sync(query: str, max_results: int = 5) -> list[dict[str, Any]]:
    import yt_dlp

    cap = max(1, min(int(max_results), 10))
    opts = {
        "quiet": True,
        "no_warnings": True,
        "extract_flat": True,
        "skip_download": True,
        "playlistend": cap,
    }
    entries: list[dict[str, Any]] = []
    with yt_dlp.YoutubeDL(opts) as ydl:
        # For time-sensitive queries ("today", "latest", "rasi palan", etc.), sort by upload date
        # using YouTube's sp=CAI%3D filter so we get today's uploads instead of month-old hits.
        if _RECENCY_YT_RE.search(query or ""):
            try:
                recent_url = f"https://www.youtube.com/results?search_query={quote_plus(query.strip())}&sp=CAI%253D"
                info = ydl.extract_info(recent_url, download=False)
                entries = [e for e in ((info or {}).get("entries") or []) if e and e.get("id")]
            except Exception:
                entries = []
        if not entries:
            info = ydl.extract_info(f"ytsearch{cap}:{query}", download=False)
            entries = (info or {}).get("entries") or []
    results: list[dict[str, Any]] = []
    for idx, ent in enumerate(entries[:cap], start=1):
        vid = str(ent.get("id") or "")
        if not vid:
            continue
        results.append(
            {
                "index": str(idx),
                "video_id": vid,
                "title": str(ent.get("title") or vid),
                "url": f"https://www.youtube.com/watch?v={vid}",
                "channel": str(ent.get("channel") or ent.get("uploader") or ""),
                "duration_sec": ent.get("duration"),
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            }
        )
    return results


async def search_youtube_videos(query: str, max_results: int = 5) -> list[dict[str, Any]]:
    """Search YouTube directly via yt-dlp returning real video IDs and metadata."""
    try:
        return await asyncio.to_thread(_search_youtube_sync, query, max_results)
    except Exception:
        return []


def _fetch_transcript_sync(video_id: str, languages: tuple[str, ...] = ("en", "en-IN", "ta")) -> dict[str, Any]:
    from youtube_transcript_api import YouTubeTranscriptApi

    api = YouTubeTranscriptApi()
    fetched = None
    if hasattr(api, "fetch"):
        try:
            fetched = api.fetch(video_id, languages=list(languages))
        except Exception:
            tlist = api.list(video_id)
            first = next(iter(tlist), None)
            if first is not None:
                fetched = first.fetch()
    elif hasattr(YouTubeTranscriptApi, "get_transcript"):
        try:
            fetched = YouTubeTranscriptApi.get_transcript(video_id, languages=list(languages))
        except Exception:
            if hasattr(YouTubeTranscriptApi, "list_transcripts"):
                tlist = YouTubeTranscriptApi.list_transcripts(video_id)
                first = next(iter(tlist), None)
                if first is not None:
                    fetched = first.fetch()

    if fetched is None:
        return {"ok": False, "error": f"No captions/transcript available for video {video_id}."}

    entries = list(fetched)
    parts: list[str] = []
    for item in entries:
        txt = item.get("text") if isinstance(item, dict) else getattr(item, "text", "")
        if txt and txt.strip():
            parts.append(txt.strip())

    full_text = " ".join(parts).strip()
    if not full_text:
        return {"ok": False, "error": f"Transcript was empty for {video_id}."}

    return {
        "ok": True,
        "video_id": video_id,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "segments_count": len(parts),
        "char_count": len(full_text),
        "transcript": full_text[:18000],
    }


def _groq_whisper_transcribe_sync(audio_path: Path) -> dict[str, Any]:
    """Transcribe downloaded audio via Groq Whisper API (fast, supports Tamil & English)."""
    api_key = os.environ.get("GROQ_API_KEY", "").strip()
    if not api_key:
        return {"ok": False, "error": "GROQ_API_KEY not configured"}
    try:
        with audio_path.open("rb") as fh:
            resp = httpx.post(
                "https://api.groq.com/openai/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {api_key}"},
                data={"model": "whisper-large-v3-turbo", "response_format": "text"},
                files={"file": (audio_path.name, fh, "application/octet-stream")},
                timeout=45.0,
            )
        if resp.status_code != 200:
            return {"ok": False, "error": f"Groq Whisper HTTP {resp.status_code}: {resp.text[:200]}"}
        txt = resp.text.strip()
        if not txt:
            return {"ok": False, "error": "Groq Whisper returned empty text."}
        return {"ok": True, "text": txt, "source": "groq_whisper"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _whisper_fallback_sync(video_id: str) -> dict[str, Any]:
    """Download audio via yt-dlp and transcribe via Groq Whisper (or local faster-whisper) when captions are disabled."""
    import yt_dlp

    url = f"https://www.youtube.com/watch?v={video_id}"
    with tempfile.TemporaryDirectory() as td:
        out_tmpl = str(Path(td) / "%(id)s.%(ext)s")
        opts = {
            "quiet": True,
            "no_warnings": True,
            "format": "bestaudio[filesize<24M]/worstaudio/bestaudio",
            "outtmpl": out_tmpl,
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.download([url])
        files = list(Path(td).glob(f"{video_id}.*"))
        if not files:
            return {"ok": False, "error": "Audio download failed for Whisper fallback."}

        groq_res = _groq_whisper_transcribe_sync(files[0])
        if groq_res.get("ok") and groq_res.get("text"):
            txt = str(groq_res["text"]).strip()
            return {
                "ok": True,
                "video_id": video_id,
                "url": url,
                "segments_count": 1,
                "char_count": len(txt),
                "transcript": txt[:18000],
                "source": "groq_whisper",
            }

        try:
            from paradox.voice.stt import OfflineSTTEngine

            stt = OfflineSTTEngine(model_size="base")
            res = stt.transcribe_bytes(files[0].read_bytes(), suffix=files[0].suffix)
            if res.get("ok") and res.get("text"):
                txt = str(res["text"]).strip()
                return {
                    "ok": True,
                    "video_id": video_id,
                    "url": url,
                    "segments_count": 1,
                    "char_count": len(txt),
                    "transcript": txt[:18000],
                    "source": "whisper_fallback",
                }
            return {"ok": False, "error": res.get("error") or groq_res.get("error") or "Whisper transcription empty."}
        except Exception as exc:
            return {"ok": False, "error": f"{groq_res.get('error', '')}; local whisper: {exc}".strip("; ")}


def _gemini_watch_youtube_sync(video_id: str, question: str = "") -> dict[str, Any]:
    """Watch and analyze a YouTube video directly via Gemini multimodal video understanding (no captions needed)."""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return {"ok": False, "error": "GEMINI_API_KEY not configured"}
    yt_url = f"https://www.youtube.com/watch?v={video_id}"
    prompt = (question or "").strip() or (
        "Watch and listen to this entire YouTube video carefully (including spoken Tamil/English audio and on-screen text). "
        "Provide a clear, accurate, structured summary of the video's actual content and key takeaways."
    )
    model = os.environ.get("PARADOX_GEMINI_VIDEO_MODEL", "gemini-3.5-flash-lite").strip() or "gemini-3.5-flash-lite"
    endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
    payload = {
        "contents": [
            {
                "parts": [
                    {"file_data": {"file_uri": yt_url}},
                    {"text": prompt},
                ]
            }
        ]
    }
    try:
        resp = httpx.post(endpoint, json=payload, timeout=60.0)
        if resp.status_code != 200:
            return {"ok": False, "error": f"Gemini video HTTP {resp.status_code}: {resp.text[:220]}"}
        data = resp.json()
        parts = (((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
        text = "\n".join(str(p.get("text") or "") for p in parts if isinstance(p, dict) and p.get("text")).strip()
        if not text:
            return {"ok": False, "error": "Gemini video analysis returned empty text."}
        return {
            "ok": True,
            "video_id": video_id,
            "url": yt_url,
            "segments_count": 1,
            "char_count": len(text),
            "transcript": text[:18000],
            "source": f"gemini_video:{model}",
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


async def fetch_youtube_transcript(url_or_id: str, languages: tuple[str, ...] = ("en", "en-IN", "ta")) -> dict[str, Any]:
    """Fetch YouTube captions asynchronously (accepts URL, ID, search URL, or query), with Whisper & Gemini fallbacks."""
    vid = extract_youtube_video_id(url_or_id)
    title = ""
    if not vid:
        search_q = url_or_id
        if "youtube.com/results" in url_or_id:
            sq = parse_qs(urlparse(url_or_id).query).get("search_query")
            if sq and sq[0]:
                search_q = sq[0]
        hits = await search_youtube_videos(search_q, max_results=1)
        if hits:
            vid = hits[0]["video_id"]
            title = hits[0]["title"]
    if not vid:
        return {"ok": False, "error": f"Could not extract or find a valid YouTube video for '{url_or_id}'."}
    try:
        res = await asyncio.to_thread(_fetch_transcript_sync, vid, languages)
        if res.get("ok"):
            if title:
                res["title"] = title
            return res
    except Exception as exc:
        res = {"ok": False, "video_id": vid, "error": f"YouTube captions unavailable: {exc}"}

    # 1. Whisper fallback (Groq Whisper -> local Whisper) when captions are unavailable
    try:
        w_res = await asyncio.to_thread(_whisper_fallback_sync, vid)
        if w_res.get("ok"):
            if title:
                w_res["title"] = title
            return w_res
    except Exception:
        pass

    # 2. Gemini direct YouTube video watching fallback
    try:
        g_res = await asyncio.to_thread(_gemini_watch_youtube_sync, vid, "")
        if g_res.get("ok"):
            if title:
                g_res["title"] = title
            return g_res
    except Exception:
        pass
    return res


async def watch_youtube_video(url_or_id: str, question: str = "") -> dict[str, Any]:
    """Watch and analyze a YouTube video (Gemini multimodal first, then captions/Whisper fallback)."""
    vid = extract_youtube_video_id(url_or_id)
    title = ""
    if not vid:
        hits = await search_youtube_videos(url_or_id, max_results=1)
        if hits:
            vid = hits[0]["video_id"]
            title = hits[0]["title"]
    if not vid:
        return {"ok": False, "error": f"Could not extract or find a valid YouTube video for '{url_or_id}'."}

    g_res = await asyncio.to_thread(_gemini_watch_youtube_sync, vid, question)
    if g_res.get("ok"):
        if title:
            g_res["title"] = title
        return g_res

    t_res = await fetch_youtube_transcript(vid)
    if t_res.get("ok"):
        if title:
            t_res["title"] = title
        return t_res
    return {"ok": False, "video_id": vid, "error": g_res.get("error") or t_res.get("error") or "Video analysis failed."}


def _extract_keyframes_sync(
    video_id: str,
    output_dir: Path,
    max_frames: int = 5,
) -> list[dict[str, str]]:
    """Extract scene-change keyframes via yt-dlp + ffmpeg, with thumbnail fallback."""
    import requests
    from PIL import Image
    import io

    output_dir.mkdir(parents=True, exist_ok=True)
    url = f"https://www.youtube.com/watch?v={video_id}"
    frames: list[dict[str, str]] = []
    ffmpeg_bin = shutil.which("ffmpeg")

    if ffmpeg_bin:
        try:
            import yt_dlp

            with tempfile.TemporaryDirectory() as td:
                v_tmpl = str(Path(td) / f"{video_id}.%(ext)s")
                opts = {
                    "quiet": True,
                    "no_warnings": True,
                    "format": "bestvideo[height<=720][filesize<45M]/worst[ext=mp4]/best[height<=720]",
                    "outtmpl": v_tmpl,
                }
                with yt_dlp.YoutubeDL(opts) as ydl:
                    ydl.download([url])
                v_files = list(Path(td).glob(f"{video_id}.*"))
                if v_files:
                    out_pattern = str(output_dir / f"yt_{video_id}_%02d.jpg")
                    subprocess.run(
                        [
                            ffmpeg_bin,
                            "-y",
                            "-i",
                            str(v_files[0]),
                            "-vf",
                            "select='gt(scene,0.32)',scale=960:-1",
                            "-vsync",
                            "vfr",
                            "-frames:v",
                            str(max(1, min(max_frames, 8))),
                            out_pattern,
                        ],
                        capture_output=True,
                        timeout=45,
                        check=False,
                    )
                    for idx, fp in enumerate(sorted(output_dir.glob(f"yt_{video_id}_*.jpg")), start=1):
                        frames.append(
                            {
                                "path": str(fp),
                                "filename": fp.name,
                                "caption": f"Video Keyframe #{idx}",
                                "url": url,
                            }
                        )
        except Exception:
            pass

    if not frames:
        for idx, thumb_name in enumerate(("maxresdefault.jpg", "hqdefault.jpg"), start=1):
            t_url = f"https://i.ytimg.com/vi/{video_id}/{thumb_name}"
            try:
                r = requests.get(t_url, timeout=8)
                if r.status_code == 200 and len(r.content) > 4000:
                    img = Image.open(io.BytesIO(r.content)).convert("RGB")
                    out_p = output_dir / f"yt_{video_id}_thumb_{idx}.jpg"
                    img.save(out_p, format="JPEG", quality=88)
                    frames.append(
                        {
                            "path": str(out_p),
                            "filename": out_p.name,
                            "caption": f"Video Preview Frame #{idx}",
                            "url": url,
                        }
                    )
                    break
            except Exception:
                continue
    return frames


async def extract_youtube_keyframes(
    video_id: str,
    output_dir: Path = RESEARCH_IMAGES_DIR,
    max_frames: int = 5,
) -> list[dict[str, str]]:
    """Extract representative visual frames from a YouTube video asynchronously."""
    return await asyncio.to_thread(_extract_keyframes_sync, video_id, output_dir, max_frames)
