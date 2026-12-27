"""Ultra-premium 16:9 PowerPoint (.pptx) generator with editorial light canvas, borderless rounded cards, and diverse layouts."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, MSO_AUTO_SIZE, PP_ALIGN
from pptx.util import Inches, Pt

_FONT_NAME = "Inter"

_PPTX_THEMES: dict[str, dict[str, RGBColor]] = {
    "ocean_navy": {
        "hero_bg": RGBColor(11, 23, 44),
        "canvas": RGBColor(248, 250, 252),
        "card": RGBColor(255, 255, 255),
        "card_tint": RGBColor(241, 245, 249),
        "shadow": RGBColor(218, 226, 238),
        "accent": RGBColor(2, 132, 199),
        "accent_soft": RGBColor(224, 242, 254),
        "text": RGBColor(15, 23, 42),
        "muted": RGBColor(100, 116, 139),
        "hero_text": RGBColor(248, 250, 252),
        "hero_muted": RGBColor(148, 163, 184),
    },
    "emerald_eco": {
        "hero_bg": RGBColor(6, 42, 34),
        "canvas": RGBColor(247, 251, 249),
        "card": RGBColor(255, 255, 255),
        "card_tint": RGBColor(236, 253, 245),
        "shadow": RGBColor(209, 231, 221),
        "accent": RGBColor(5, 150, 105),
        "accent_soft": RGBColor(209, 250, 229),
        "text": RGBColor(15, 35, 28),
        "muted": RGBColor(82, 110, 99),
        "hero_text": RGBColor(240, 253, 244),
        "hero_muted": RGBColor(167, 243, 208),
    },
    "slate_tech": {
        "hero_bg": RGBColor(15, 23, 42),
        "canvas": RGBColor(248, 250, 252),
        "card": RGBColor(255, 255, 255),
        "card_tint": RGBColor(241, 245, 249),
        "shadow": RGBColor(216, 222, 233),
        "accent": RGBColor(79, 70, 229),
        "accent_soft": RGBColor(224, 231, 255),
        "text": RGBColor(15, 23, 42),
        "muted": RGBColor(100, 116, 139),
        "hero_text": RGBColor(248, 250, 252),
        "hero_muted": RGBColor(148, 163, 184),
    },
    "crimson_exec": {
        "hero_bg": RGBColor(38, 14, 18),
        "canvas": RGBColor(252, 249, 248),
        "card": RGBColor(255, 255, 255),
        "card_tint": RGBColor(254, 242, 242),
        "shadow": RGBColor(235, 218, 218),
        "accent": RGBColor(185, 28, 28),
        "accent_soft": RGBColor(254, 226, 226),
        "text": RGBColor(28, 18, 20),
        "muted": RGBColor(115, 90, 95),
        "hero_text": RGBColor(255, 247, 247),
        "hero_muted": RGBColor(252, 165, 165),
    },
    "royal_violet": {
        "hero_bg": RGBColor(28, 16, 52),
        "canvas": RGBColor(249, 248, 253),
        "card": RGBColor(255, 255, 255),
        "card_tint": RGBColor(243, 238, 255),
        "shadow": RGBColor(224, 216, 240),
        "accent": RGBColor(109, 40, 217),
        "accent_soft": RGBColor(237, 233, 254),
        "text": RGBColor(24, 16, 44),
        "muted": RGBColor(107, 99, 130),
        "hero_text": RGBColor(245, 243, 255),
        "hero_muted": RGBColor(196, 181, 253),
    },
    "amber_gold": {
        "hero_bg": RGBColor(28, 34, 56),
        "canvas": RGBColor(255, 252, 240),
        "card": RGBColor(255, 255, 255),
        "card_tint": RGBColor(254, 243, 199),
        "shadow": RGBColor(238, 224, 185),
        "accent": RGBColor(217, 119, 6),
        "accent_soft": RGBColor(254, 240, 138),
        "text": RGBColor(30, 27, 22),
        "muted": RGBColor(108, 94, 72),
        "hero_text": RGBColor(254, 249, 195),
        "hero_muted": RGBColor(253, 224, 71),
    },
}


def _parse_hex_rgb(hex_str: str) -> RGBColor | None:
    s = (hex_str or "").strip().lstrip("#")
    if len(s) == 6:
        try:
            return RGBColor(int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except Exception:
            return None
    return None


def _wcag_luminance(c: RGBColor) -> float:
    def _lin(ch: int) -> float:
        v = ch / 255.0
        return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(c[0]) + 0.7152 * _lin(c[1]) + 0.0722 * _lin(c[2])


def _wcag_text_color(bg: RGBColor, dark: RGBColor = RGBColor(15, 23, 42), light: RGBColor = RGBColor(255, 255, 255)) -> RGBColor:
    """Pick dark or light text with the highest WCAG contrast ratio against bg."""
    lum = _wcag_luminance(bg)
    c_dark = (max(lum, 0.0) + 0.05) / (min(lum, 0.0) + 0.05)
    c_light = (max(lum, 1.0) + 0.05) / (min(lum, 1.0) + 0.05)
    return dark if c_dark >= c_light else light


def _tint_with_white(c: RGBColor, ratio: float = 0.85) -> RGBColor:
    return RGBColor(
        int(c[0] * (1 - ratio) + 255 * ratio),
        int(c[1] * (1 - ratio) + 255 * ratio),
        int(c[2] * (1 - ratio) + 255 * ratio),
    )


def _clean_bullet_text(txt: str) -> str:
    """Strip redundant 'Left:' / 'Right:' prefixes when LLM assumes 2-column split."""
    return re.sub(r"^(?:Left|Right)\s*:\s*", "", str(txt or "").strip(), flags=re.IGNORECASE)


def _fit_picture_box(img_path: Path, max_w: float, max_h: float) -> tuple[float, float]:
    """Compute aspect-ratio-preserving (width, height) in inches within (max_w, max_h)."""
    try:
        with Image.open(img_path) as im:
            w, h = im.size
        if w <= 0 or h <= 0:
            return max_w, max_h
        ratio = min(max_w / w, max_h / h)
        return w * ratio, h * ratio
    except Exception:
        return max_w, max_h


def _round_image_corners(img_path: Path, radius_px: int = 28) -> Path:
    """Create a temporary rounded-corner PNG copy of an image for seamless card integration."""
    try:
        with Image.open(img_path) as im:
            rgba = im.convert("RGBA")
            w, h = rgba.size
            mask = Image.new("L", (w, h), 0)
            draw = ImageDraw.Draw(mask)
            r = max(12, min(radius_px, min(w, h) // 10))
            draw.rounded_rectangle([0, 0, w, h], radius=r, fill=255)
            rgba.putalpha(mask)
            out = img_path.with_name(f"{img_path.stem}_rnd.png")
            rgba.save(out, format="PNG")
            return out
    except Exception:
        return img_path


def _add_elevated_card(
    slide,
    left: float,
    top: float,
    width: float,
    height: float,
    *,
    fill_color: RGBColor,
    shadow_color: RGBColor,
    accent_top_color: RGBColor | None = None,
    corner_radius: float = 0.04,
):
    """Draw a borderless rounded card with a subtle layered shadow and optional top accent."""
    sh = slide.shapes.add_shape(
        MSO_SHAPE.ROUNDED_RECTANGLE,
        Inches(left + 0.05),
        Inches(top + 0.06),
        Inches(width),
        Inches(height),
    )
    sh.adjustments[0] = corner_radius
    sh.fill.solid()
    sh.fill.fore_color.rgb = shadow_color
    sh.line.fill.background()

    card = slide.shapes.add_shape(
        MSO_SHAPE.ROUNDED_RECTANGLE,
        Inches(left),
        Inches(top),
        Inches(width),
        Inches(height),
    )
    card.adjustments[0] = corner_radius
    card.fill.solid()
    card.fill.fore_color.rgb = fill_color
    card.line.fill.background()

    if accent_top_color is not None:
        strip = slide.shapes.add_shape(
            MSO_SHAPE.ROUNDED_RECTANGLE,
            Inches(left + 0.25),
            Inches(top),
            Inches(min(1.4, width * 0.35)),
            Inches(0.06),
        )
        strip.fill.solid()
        strip.fill.fore_color.rgb = accent_top_color
        strip.line.fill.background()
    return card


def _create_pptx_sync(
    *,
    output_path: Path,
    title: str,
    subtitle: str,
    slides_data: list[dict[str, Any]],
    image_paths: list[str] | None = None,
    comparison_table: dict[str, Any] | None = None,
    key_takeaways: list[str] | None = None,
    theme: str = "ocean_navy",
    theme_colors: dict[str, str] | None = None,
) -> Path:
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[6]

    pal = dict(_PPTX_THEMES.get(theme, _PPTX_THEMES["ocean_navy"]))
    if isinstance(theme_colors, dict):
        hero_c = _parse_hex_rgb(str(theme_colors.get("hero_hex") or ""))
        acc_c = _parse_hex_rgb(str(theme_colors.get("accent_hex") or ""))
        if hero_c:
            pal["hero_bg"] = hero_c
            pal["hero_text"] = _wcag_text_color(hero_c, dark=RGBColor(20, 20, 22), light=RGBColor(248, 250, 252))
            pal["hero_muted"] = RGBColor(75, 72, 65) if _wcag_luminance(hero_c) > 0.4 else RGBColor(186, 198, 214)
        if acc_c:
            pal["accent"] = acc_c
            pal["accent_soft"] = _tint_with_white(acc_c, 0.84)
            # Ensure accent text on light card/pill keeps >=4.5 contrast; darken slightly if bright yellow
            if _wcag_luminance(acc_c) > 0.45:
                pal["accent_text"] = RGBColor(146, 64, 14)
            else:
                pal["accent_text"] = acc_c
    if "accent_text" not in pal:
        pal["accent_text"] = pal["accent"]

    def _paint_bg(slide, color: RGBColor) -> None:
        bg = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(0), Inches(0), prs.slide_width, prs.slide_height)
        bg.fill.solid()
        bg.fill.fore_color.rgb = color
        bg.line.fill.background()

    def _add_header(slide, tag: str, heading: str) -> None:
        # Category pill badge
        pill = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(0.85), Inches(0.48), Inches(2.2), Inches(0.32))
        pill.adjustments[0] = 0.5
        pill.fill.solid()
        pill.fill.fore_color.rgb = pal["accent_soft"]
        pill.line.fill.background()
        ptf = pill.text_frame
        ptf.margin_left = Inches(0.12)
        ptf.margin_top = Inches(0.03)
        pp = ptf.paragraphs[0]
        pp.text = tag.upper()
        pp.font.name = _FONT_NAME
        pp.font.size = Pt(10)
        pp.font.bold = True
        pp.font.color.rgb = pal["accent_text"]

        # Action Title
        ht = slide.shapes.add_textbox(Inches(0.85), Inches(0.88), Inches(11.6), Inches(0.78))
        htf = ht.text_frame
        htf.word_wrap = True
        htf.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
        hp = htf.paragraphs[0]
        hp.text = heading
        hp.font.name = _FONT_NAME
        hp.font.size = Pt(28)
        hp.font.bold = True
        hp.font.color.rgb = pal["text"]

    # --- 1. DARK ARCHITECTURAL HERO COVER ---
    s0 = prs.slides.add_slide(blank_layout)
    _paint_bg(s0, pal["hero_bg"])

    # Cover badge pill
    cpill = s0.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, Inches(0.95), Inches(1.45), Inches(2.5), Inches(0.36))
    cpill.adjustments[0] = 0.5
    cpill.fill.solid()
    cpill.fill.fore_color.rgb = pal["accent"]
    cpill.line.fill.background()
    cpf = cpill.text_frame.paragraphs[0]
    cpf.text = "EXECUTIVE BRIEF"
    cpf.alignment = PP_ALIGN.CENTER
    cpf.font.name = _FONT_NAME
    cpf.font.size = Pt(10)
    cpf.font.bold = True
    cpf.font.color.rgb = _wcag_text_color(pal["accent"])

    # Pick a cover image not used on any content slide (avoids duplicate hero vs slide image)
    used_slide_paths = {str(s.get("image_path") or "") for s in slides_data if s.get("image_path")}
    avail_imgs = [Path(p) for p in (image_paths or []) if p and Path(p).is_file()]
    hero_img = next((p for p in avail_imgs if str(p) not in used_slide_paths), None)
    title_w = 6.35 if hero_img else 11.2
    tb = s0.shapes.add_textbox(Inches(0.95), Inches(2.05), Inches(title_w), Inches(3.5))
    tf = tb.text_frame
    tf.word_wrap = True
    tf.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
    p0 = tf.paragraphs[0]
    p0.text = title
    p0.font.name = _FONT_NAME
    p0.font.size = Pt(34 if hero_img else 44)
    p0.font.bold = True
    p0.font.color.rgb = pal["hero_text"]

    if subtitle:
        p1 = tf.add_paragraph()
        p1.text = subtitle
        p1.space_before = Pt(16)
        p1.font.name = _FONT_NAME
        p1.font.size = Pt(18)
        p1.font.color.rgb = pal["hero_muted"]

    # Subtle bottom metadata line
    cft = s0.shapes.add_textbox(Inches(0.95), Inches(6.75), Inches(6.5), Inches(0.35))
    cfp = cft.text_frame.paragraphs[0]
    cfp.text = "Prepared by PARADOX  •  Research-Grounded Presentation"
    cfp.font.name = _FONT_NAME
    cfp.font.size = Pt(10.5)
    cfp.font.color.rgb = pal["hero_muted"]

    if hero_img:
        rnd_hero = _round_image_corners(hero_img, radius_px=34)
        pw, ph = _fit_picture_box(rnd_hero, 4.4, 4.6)
        px = 8.05 + max(0.0, (4.4 - pw) / 2.0)
        py = 1.45 + max(0.0, (4.6 - ph) / 2.0)
        try:
            s0.shapes.add_picture(str(rnd_hero), Inches(px), Inches(py), width=Inches(pw), height=Inches(ph))
        except Exception:
            pass

    # --- 2. CONTENT SLIDES (LIGHT EDITORIAL CANVAS + BORDERLESS ELEVATED CARDS) ---
    for idx, sec in enumerate(slides_data):
        sl = prs.slides.add_slide(blank_layout)
        _paint_bg(sl, pal["canvas"])
        heading = str(sec.get("heading") or f"Section {idx + 1}")
        _add_header(sl, f"{idx + 1:02d} • INSIGHT", heading)

        bullets = sec.get("bullets") or []
        if isinstance(bullets, str):
            bullets = [b.strip() for b in bullets.splitlines() if b.strip()]
        if not bullets and sec.get("body"):
            bullets = [s.strip() for s in str(sec["body"]).split(". ") if s.strip()][:5]
        if not bullets and sec.get("focus"):
            bullets = [str(sec["focus"]).strip()]
        bullets = [_clean_bullet_text(b) for b in bullets if _clean_bullet_text(b)]

        img_raw = sec.get("image_path")
        chart_raw = sec.get("chart_path")
        img_file = Path(str(img_raw)) if img_raw and Path(str(img_raw)).is_file() else None
        chart_file = Path(str(chart_raw)) if chart_raw and Path(str(chart_raw)).is_file() else None
        visual_file = chart_file or img_file
        metrics = sec.get("metrics") or []
        layout_hint = str(sec.get("layout") or "")

        # Layout A: Hero KPI Strip
        if layout_hint == "metrics_grid" and isinstance(metrics, list) and len(metrics) >= 2 and not chart_file:
            show_m = [m for m in metrics[:4] if isinstance(m, dict)]
            if show_m:
                cw = (11.63 - 0.32 * (len(show_m) - 1)) / len(show_m)
                card_h = 2.85 if bullets else 3.8
                for m_i, m_item in enumerate(show_m):
                    mx = 0.85 + m_i * (cw + 0.32)
                    card = _add_elevated_card(
                        sl, mx, 1.95, cw, card_h,
                        fill_color=pal["card"], shadow_color=pal["shadow"], accent_top_color=pal["accent"],
                    )
                    mtf = card.text_frame
                    mtf.word_wrap = True
                    mtf.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
                    mtf.vertical_anchor = MSO_ANCHOR.MIDDLE
                    mtf.margin_left = Inches(0.24)
                    mtf.margin_right = Inches(0.22)
                    val_str = str(m_item.get("value") or "--")
                    mp0 = mtf.paragraphs[0]
                    mp0.text = val_str
                    mp0.font.name = _FONT_NAME
                    mp0.font.size = Pt(16 if len(val_str) > 14 else (24 if len(val_str) >= 7 else 30))
                    mp0.font.bold = True
                    mp0.font.color.rgb = pal["accent_text"]
                    mp1 = mtf.add_paragraph()
                    mp1.text = str(m_item.get("label") or "")
                    mp1.space_before = Pt(10)
                    mp1.font.name = _FONT_NAME
                    mp1.font.size = Pt(14)
                    mp1.font.color.rgb = pal["muted"]
                if bullets:
                    bcard = _add_elevated_card(
                        sl, 0.85, 5.1, 11.63, 1.45,
                        fill_color=pal["card_tint"], shadow_color=pal["shadow"],
                    )
                    btf = bcard.text_frame
                    btf.word_wrap = True
                    btf.vertical_anchor = MSO_ANCHOR.MIDDLE
                    btf.margin_left = Inches(0.35)
                    btf.margin_right = Inches(0.35)
                    for b_i, bullet in enumerate(bullets[:2]):
                        bp = btf.paragraphs[0] if b_i == 0 else btf.add_paragraph()
                        bp.text = f"→  {bullet}"
                        bp.font.name = _FONT_NAME
                        bp.font.size = Pt(14.5)
                        bp.font.color.rgb = pal["text"]
                        bp.space_after = Pt(6)
                continue

        # Layout B: Alternating Split Visual (Spacious Unboxed Typography + Rounded Photo Card)
        if visual_file:
            img_on_left = (idx % 2 == 1)
            text_x = 5.95 if img_on_left else 0.85
            vis_x = 0.85 if img_on_left else 7.65

            bt = sl.shapes.add_textbox(Inches(text_x), Inches(2.05), Inches(6.5), Inches(4.5))
            btf = bt.text_frame
            btf.word_wrap = True
            btf.vertical_anchor = MSO_ANCHOR.MIDDLE
            btf.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
            for b_i, bullet in enumerate(bullets[:5]):
                bp = btf.paragraphs[0] if b_i == 0 else btf.add_paragraph()
                bp.text = f"▪  {bullet}"
                bp.font.name = _FONT_NAME
                bp.font.size = Pt(17 if b_i == 0 else 15.5)
                bp.font.bold = (b_i == 0)
                bp.font.color.rgb = pal["text"] if b_i == 0 else pal["muted"]
                bp.space_after = Pt(14)

            rnd_vis = visual_file if chart_file else _round_image_corners(visual_file, radius_px=26)
            pic_w, pic_h = _fit_picture_box(rnd_vis, 4.55, 4.55)
            mat_w = pic_w + 0.28
            mat_h = pic_h + 0.28
            mat_x = vis_x + max(0.0, (4.82 - mat_w) / 2.0)
            mat_y = 1.82 + max(0.0, (4.88 - mat_h) / 2.0)
            _add_elevated_card(
                sl, mat_x, mat_y, mat_w, mat_h,
                fill_color=pal["card"], shadow_color=pal["shadow"], corner_radius=0.05,
            )
            pic_x = mat_x + 0.14
            pic_y = mat_y + 0.14
            try:
                sl.shapes.add_picture(str(rnd_vis), Inches(pic_x), Inches(pic_y), width=Inches(pic_w), height=Inches(pic_h))
            except Exception:
                pass

        # Layout C: Connected Numbered Step-Flow Cards (for 3-4 process/mechanism points)
        elif len(bullets) in (3, 4) and any(k in heading.lower() for k in ("how", "process", "step", "principle", "workflow", "stage", "operation")):
            n = len(bullets)
            cw = (11.63 - 0.3 * (n - 1)) / n
            # Subtle horizontal connector line behind step badges
            conn = sl.shapes.add_shape(MSO_SHAPE.RECTANGLE, Inches(1.4), Inches(2.58), Inches(10.5), Inches(0.04))
            conn.fill.solid()
            conn.fill.fore_color.rgb = pal["accent_soft"]
            conn.line.fill.background()

            for s_i, bullet in enumerate(bullets):
                cx = 0.85 + s_i * (cw + 0.3)
                _add_elevated_card(
                    sl, cx, 2.25, cw, 3.85,
                    fill_color=pal["card"], shadow_color=pal["shadow"], accent_top_color=pal["accent"],
                )
                badge = sl.shapes.add_shape(MSO_SHAPE.OVAL, Inches(cx + 0.28), Inches(2.55), Inches(0.56), Inches(0.56))
                badge.fill.solid()
                badge.fill.fore_color.rgb = pal["accent"]
                badge.line.fill.background()
                btf_b = badge.text_frame
                btf_b.vertical_anchor = MSO_ANCHOR.MIDDLE
                bp_b = btf_b.paragraphs[0]
                bp_b.text = f"{s_i + 1:02d}"
                bp_b.alignment = PP_ALIGN.CENTER
                bp_b.font.name = _FONT_NAME
                bp_b.font.size = Pt(14)
                bp_b.font.bold = True
                bp_b.font.color.rgb = pal["card"]

                tb_s = sl.shapes.add_textbox(Inches(cx + 0.26), Inches(3.32), Inches(cw - 0.52), Inches(2.5))
                tf_s = tb_s.text_frame
                tf_s.word_wrap = True
                tf_s.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
                p_s = tf_s.paragraphs[0]
                p_s.text = bullet
                p_s.font.name = _FONT_NAME
                p_s.font.size = Pt(15)
                p_s.font.color.rgb = pal["text"]

        # Layout D: Two-Column Elevated Cards
        elif len(bullets) >= 4:
            mid = (len(bullets) + 1) // 2
            for col_i, col_bullets in enumerate((bullets[:mid], bullets[mid:])):
                cx = 0.85 + col_i * 5.98
                card = _add_elevated_card(
                    sl, cx, 1.85, 5.65, 4.85,
                    fill_color=pal["card"] if col_i == 0 else pal["card_tint"],
                    shadow_color=pal["shadow"],
                    accent_top_color=pal["accent"] if col_i == 0 else None,
                )
                btf = card.text_frame
                btf.word_wrap = True
                btf.margin_left = Inches(0.35)
                btf.margin_right = Inches(0.35)
                btf.margin_top = Inches(0.35)
                for b_i, bullet in enumerate(col_bullets):
                    bp = btf.paragraphs[0] if b_i == 0 else btf.add_paragraph()
                    bp.text = f"•  {bullet}"
                    bp.font.name = _FONT_NAME
                    bp.font.size = Pt(15.5)
                    bp.font.color.rgb = pal["text"]
                    bp.space_after = Pt(12)

        # Layout E: Clean Elevated Single Card
        else:
            card = _add_elevated_card(
                sl, 0.85, 1.85, 11.63, 4.85,
                fill_color=pal["card"], shadow_color=pal["shadow"], accent_top_color=pal["accent"],
            )
            btf = card.text_frame
            btf.word_wrap = True
            btf.margin_left = Inches(0.45)
            btf.margin_right = Inches(0.45)
            btf.margin_top = Inches(0.42)
            for b_i, bullet in enumerate(bullets[:6]):
                bp = btf.paragraphs[0] if b_i == 0 else btf.add_paragraph()
                bp.text = f"•  {bullet}"
                bp.font.name = _FONT_NAME
                bp.font.size = Pt(17)
                bp.font.color.rgb = pal["text"]
                bp.space_after = Pt(14)

    # --- 3. EXECUTIVE COMPARISON TABLE SLIDE ---
    if comparison_table and isinstance(comparison_table.get("headers"), list) and isinstance(comparison_table.get("rows"), list):
        headers = [str(h) for h in comparison_table["headers"][:5]]
        rows = [[str(c) for c in r[:len(headers)]] for r in comparison_table["rows"][:6] if isinstance(r, list)]
        if headers and rows:
            sl_t = prs.slides.add_slide(blank_layout)
            _paint_bg(sl_t, pal["canvas"])
            _add_header(sl_t, "COMPARISON", str(comparison_table.get("title") or "Comparison Matrix"))
            tbl_shape = sl_t.shapes.add_table(len(rows) + 1, len(headers), Inches(0.85), Inches(1.9), Inches(11.63), Inches(4.7))
            tbl = tbl_shape.table
            for c_i, h_txt in enumerate(headers):
                cell = tbl.cell(0, c_i)
                cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                cell.margin_left = Inches(0.18)
                cell.margin_right = Inches(0.18)
                cell.fill.solid()
                cell.fill.fore_color.rgb = pal["hero_bg"]
                p = cell.text_frame.paragraphs[0]
                p.text = h_txt
                p.font.name = _FONT_NAME
                p.font.bold = True
                p.font.size = Pt(14)
                p.font.color.rgb = pal["hero_text"]
            for r_i, row_vals in enumerate(rows, start=1):
                for c_i, val in enumerate(row_vals):
                    cell = tbl.cell(r_i, c_i)
                    cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                    cell.margin_left = Inches(0.18)
                    cell.margin_right = Inches(0.18)
                    cell.fill.solid()
                    cell.fill.fore_color.rgb = pal["card"] if r_i % 2 == 1 else pal["card_tint"]
                    p = cell.text_frame.paragraphs[0]
                    p.text = val
                    p.font.name = _FONT_NAME
                    p.font.size = Pt(13.5)
                    p.font.color.rgb = pal["text"]

    # --- 4. KEY TAKEAWAYS SUMMARY SLIDE ---
    if key_takeaways:
        sl_k = prs.slides.add_slide(blank_layout)
        _paint_bg(sl_k, pal["canvas"])
        _add_header(sl_k, "SUMMARY", "Key Takeaways")
        card = _add_elevated_card(
            sl_k, 0.85, 1.85, 11.63, 4.85,
            fill_color=pal["card"], shadow_color=pal["shadow"], accent_top_color=pal["accent"],
        )
        btf = card.text_frame
        btf.word_wrap = True
        btf.margin_left = Inches(0.45)
        btf.margin_right = Inches(0.45)
        btf.margin_top = Inches(0.4)
        for k_i, item in enumerate(key_takeaways[:6]):
            kp = btf.paragraphs[0] if k_i == 0 else btf.add_paragraph()
            kp.text = f"✓  {item}"
            kp.font.name = _FONT_NAME
            kp.font.size = Pt(16.5)
            kp.font.color.rgb = pal["text"]
            kp.space_after = Pt(13)

    # Stamp exact dynamic footer counts after all slides are built
    total_slides = len(prs.slides)
    for s_idx, sl in enumerate(prs.slides):
        if s_idx == 0:
            continue
        ft = sl.shapes.add_textbox(Inches(0.85), Inches(7.02), Inches(11.6), Inches(0.3))
        fp = ft.text_frame.paragraphs[0]
        fp.text = f"{title[:55]}   •   {s_idx + 1:02d} / {total_slides:02d}"
        fp.alignment = PP_ALIGN.RIGHT
        fp.font.name = _FONT_NAME
        fp.font.size = Pt(9.5)
        fp.font.color.rgb = pal["muted"]

    output_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(output_path))
    return output_path


async def create_pptx_deck(
    *,
    output_path: Path,
    title: str,
    subtitle: str,
    slides_data: list[dict[str, Any]],
    image_paths: list[str] | None = None,
    comparison_table: dict[str, Any] | None = None,
    key_takeaways: list[str] | None = None,
    theme: str = "ocean_navy",
    theme_colors: dict[str, str] | None = None,
) -> Path:
    """Create a 16:9 PowerPoint deck asynchronously."""
    return await asyncio.to_thread(
        _create_pptx_sync,
        output_path=output_path,
        title=title,
        subtitle=subtitle,
        slides_data=slides_data,
        image_paths=image_paths,
        comparison_table=comparison_table,
        key_takeaways=key_takeaways,
        theme=theme,
        theme_colors=theme_colors,
    )
