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


def _render_chart_pillow_sync(chart_spec: dict[str, Any], out_path: Path) -> dict[str, Any] | None:
    """Zero-dependency high-DPI Pillow bar/line chart renderer used when matplotlib is unavailable."""
    from PIL import ImageDraw, ImageFont

    labels = [str(x)[:18] for x in (chart_spec.get("labels") or [])]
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

    width, height = 1280, 760
    img = Image.new("RGB", (width, height), "#0D1117")
    draw = ImageDraw.Draw(img)

    def _font(size: int):
        for path in (
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        ):
            if Path(path).exists():
                return ImageFont.truetype(path, size)
        return ImageFont.load_default()

    f_title = _font(30)
    f_label = _font(20)
    f_small = _font(18)

    pad_l, pad_r, pad_t, pad_b = 110, 64, 112, 115
    plot_x0, plot_y0 = pad_l, pad_t
    plot_x1, plot_y1 = width - pad_r, height - pad_b
    plot_w = plot_x1 - plot_x0
    plot_h = plot_y1 - plot_y0

    draw.rounded_rectangle([pad_l - 24, pad_t - 24, width - pad_r + 24, height - pad_b + 36], radius=16, fill="#141922", outline="#263041", width=2)
    draw.text((pad_l - 12, 34), title, fill="#EDF2F7", font=f_title)

    max_v = max(values) if max(values) > 0 else 1.0
    nice_max = max_v * 1.18

    # Horizontal gridlines and Y-axis ticks
    for i in range(5):
        frac = i / 4.0
        y = int(plot_y1 - frac * plot_h)
        draw.line([(plot_x0, y), (plot_x1, y)], fill="#222C3B", width=1)
        tick_val = frac * nice_max
        tick_txt = f"{tick_val:g}{unit}"
        draw.text((22, y - 10), tick_txt, fill="#8B98A9", font=f_small)

    draw.line([(plot_x0, plot_y1), (plot_x1, plot_y1)], fill="#334155", width=2)

    n = len(labels)
    if ctype == "line":
        pts = []
        for idx, val in enumerate(values):
            x = int(plot_x0 + (idx + 0.5) * (plot_w / n))
            y = int(plot_y1 - (val / nice_max) * plot_h)
            pts.append((x, y))
        if len(pts) > 1:
            draw.line(pts, fill="#3B82F6", width=5)
        for (x, y), label, val in zip(pts, labels, values):
            draw.ellipse([x - 8, y - 8, x + 8, y + 8], fill="#60A5FA", outline="#0D1117", width=2)
            draw.text((x - 28, y - 34), f"{val:g}{unit}", fill="#EDF2F7", font=f_small)
            draw.text((x - 38, plot_y1 + 14), label, fill="#A8B5C7", font=f_label)
    else:
        slot = plot_w / n
        bar_w = max(28, int(slot * 0.56))
        palette = ["#3B82F6", "#60A5FA", "#38BDF8", "#818CF8", "#22C55E"]
        for idx, (label, val) in enumerate(zip(labels, values)):
            cx = plot_x0 + (idx + 0.5) * slot
            bx0 = int(cx - bar_w / 2)
            bx1 = int(cx + bar_w / 2)
            bh = max(4, int((val / nice_max) * plot_h))
            by0 = plot_y1 - bh
            col = palette[idx % len(palette)]
            draw.rounded_rectangle([bx0, by0, bx1, plot_y1], radius=8, fill=col)
            val_txt = f"{val:g}{unit}"
            draw.text((int(cx - len(val_txt) * 5.2), max(plot_y0, by0 - 30)), val_txt, fill="#EDF2F7", font=f_small)
            draw.text((int(cx - len(label) * 5.2), plot_y1 + 16), label, fill="#A8B5C7", font=f_label)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    img.save(out_path, format="PNG")
    return {
        "ok": True,
        "path": str(out_path),
        "filename": out_path.name,
        "caption": title,
        "renderer": "pillow",
    }


async def render_data_chart(
    chart_spec: dict[str, Any],
    *,
    output_path: Path | None = None,
    output_dir: Path = RESEARCH_IMAGES_DIR,
) -> dict[str, Any] | None:
    """Render a crisp dark-theme chart image via Matplotlib or pure-Pillow fallback."""
    target = output_path or (output_dir / f"chart_{int(time.time() * 1000)}.png")
    try:
        res = await asyncio.to_thread(_render_chart_sync, chart_spec, target)
        if res:
            return res
    except Exception:
        pass
    try:
        return await asyncio.to_thread(_render_chart_pillow_sync, chart_spec, target)
    except Exception:
        return None
