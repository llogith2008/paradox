"""AI Image Generation (Hugging Face FLUX / Gemini) and Matplotlib Data Chart Engine."""

from __future__ import annotations

import asyncio
import base64
import io
import os
import time
from pathlib import Path
from typing import Any

import requests
from PIL import Image

from paradox.config import RESEARCH_IMAGES_DIR


def _generate_hf_flux_sync(prompt: str, out_path: Path) -> dict[str, Any] | None:
    hf_token = os.environ.get("HF_TOKEN", "").strip()
    if not hf_token:
        return None
    try:
        resp = requests.post(
            "https://router.huggingface.co/hf-inference/models/black-forest-labs/FLUX.1-schnell",
            headers={"Authorization": f"Bearer {hf_token}", "Content-Type": "application/json"},
            json={"inputs": prompt},
            timeout=45,
        )
        if resp.status_code == 200 and resp.content and len(resp.content) > 2000:
            img = Image.open(io.BytesIO(resp.content)).convert("RGB")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            img.save(out_path, format="JPEG", quality=90)
            return {
                "ok": True,
                "path": str(out_path),
                "filename": out_path.name,
                "width": img.width,
                "height": img.height,
                "provider": "huggingface-flux",
            }
    except Exception:
        pass
    return None


def _generate_gemini_image_sync(prompt: str, out_path: Path) -> dict[str, Any] | None:
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        return None
    for model_id in ("gemini-2.5-flash-image", "gemini-3.1-flash-image", "gemini-3.1-flash-lite-image"):
        try:
            resp = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model_id}:generateContent?key={api_key}",
                json={
                    "contents": [{"parts": [{"text": prompt}]}],
                    "generationConfig": {"responseModalities": ["IMAGE"]},
                },
                timeout=45,
            )
            if resp.status_code != 200:
                continue
            candidates = resp.json().get("candidates") or []
            for cand in candidates:
                parts = (cand.get("content") or {}).get("parts") or []
                for part in parts:
                    inline = part.get("inlineData") or part.get("inline_data")
                    if inline and inline.get("data"):
                        raw = base64.b64decode(inline["data"])
                        img = Image.open(io.BytesIO(raw)).convert("RGB")
                        out_path.parent.mkdir(parents=True, exist_ok=True)
                        img.save(out_path, format="JPEG", quality=90)
                        return {
                            "ok": True,
                            "path": str(out_path),
                            "filename": out_path.name,
                            "width": img.width,
                            "height": img.height,
                            "provider": model_id,
                        }
        except Exception:
            continue
    return None


async def generate_ai_image(
    prompt: str,
    *,
    output_path: Path | None = None,
    output_dir: Path = RESEARCH_IMAGES_DIR,
) -> dict[str, Any]:
    """Generate a custom AI illustration via Gemini Flash Image (or Hugging Face FLUX)."""
    clean_p = (prompt or "").strip()
    if not clean_p:
        return {"ok": False, "error": "Empty image prompt."}

    target = output_path or (output_dir / f"ai_img_{int(time.time() * 1000)}.jpg")
    res = await asyncio.to_thread(_generate_gemini_image_sync, clean_p, target)
    if res:
        return res
    res = await asyncio.to_thread(_generate_hf_flux_sync, clean_p, target)
    if res:
        return res
    return {"ok": False, "error": "Image generation failed (check GEMINI_API_KEY / HF_TOKEN quota)."}


def _render_chart_sync(chart_spec: dict[str, Any], out_path: Path) -> dict[str, Any] | None:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    labels = [str(x)[:22] for x in (chart_spec.get("labels") or [])]
    raw_vals = chart_spec.get("values") or []
    values: list[float] = []
    for v in raw_vals:
        try:
            values.append(float(v))
        except Exception:
            values.append(0.0)
    if not labels or not values or len(labels) != len(values):
        return None

    ctype = str(chart_spec.get("type") or "bar").lower()
    title = str(chart_spec.get("title") or "Data Overview")
    unit = str(chart_spec.get("unit") or "")

    fig, ax = plt.subplots(figsize=(7.2, 4.4), dpi=180)
    fig.patch.set_facecolor("#0a1222")
    ax.set_facecolor("#121e34")

    if ctype == "line":
        ax.plot(labels, values, color="#00d4ff", linewidth=2.8, marker="o", markersize=7)
        ax.fill_between(range(len(labels)), values, color="#00d4ff", alpha=0.14)
    else:
        colors = ["#00d4ff" if i == 0 else "#38a3ff" for i in range(len(labels))]
        bars = ax.bar(labels, values, color=colors, edgecolor="#6ce8ff", linewidth=0.8)
        for bar, val in zip(bars, values):
            ax.text(
                bar.get_x() + bar.get_width() / 2.0,
                bar.get_height(),
                f"{val:g}{unit}",
                ha="center",
                va="bottom",
                color="#eef9ff",
                fontsize=9.5,
                fontweight="bold",
            )

    ax.set_title(title, color="#eef9ff", fontsize=13, fontweight="bold", pad=12)
    ax.tick_params(colors="#a8c0dc", labelsize=9.5)
    for spine in ("top", "right"):
        ax.spines[spine].set_visible(False)
    for spine in ("bottom", "left"):
        ax.spines[spine].set_color("#24446e")
    ax.grid(axis="y", color="#1e3658", linestyle="--", linewidth=0.6, alpha=0.7)
    plt.xticks(rotation=15 if len(labels) > 4 else 0, ha="right" if len(labels) > 4 else "center")
    plt.tight_layout()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, facecolor=fig.get_facecolor(), bbox_inches="tight")
    plt.close(fig)
    return {
        "ok": True,
        "path": str(out_path),
        "filename": out_path.name,
        "caption": title,
    }


async def render_data_chart(
    chart_spec: dict[str, Any],
    *,
    output_path: Path | None = None,
    output_dir: Path = RESEARCH_IMAGES_DIR,
) -> dict[str, Any] | None:
    """Render a crisp dark-theme Matplotlib chart image from structured data."""
    target = output_path or (output_dir / f"chart_{int(time.time() * 1000)}.png")
    try:
        return await asyncio.to_thread(_render_chart_sync, chart_spec, target)
    except Exception:
        return None
