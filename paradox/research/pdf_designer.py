"""Magazine-grade HTML/CSS designer and Playwright Chrome PDF renderer."""

from __future__ import annotations

import html
import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from paradox.research.browser import find_chrome_executable

logger = logging.getLogger(__name__)


_PDF_THEMES: dict[str, dict[str, str]] = {
    "ocean_navy": {"grad": "linear-gradient(135deg, #07192f 0%, #0b3b66 60%, #0077b6 100%)", "accent": "#0369a1", "badge": "#7dd3fc"},
    "emerald_eco": {"grad": "linear-gradient(135deg, #064e3b 0%, #047857 60%, #10b981 100%)", "accent": "#047857", "badge": "#a7f3d0"},
    "slate_tech": {"grad": "linear-gradient(135deg, #0f172a 0%, #1e293b 60%, #334155 100%)", "accent": "#2563eb", "badge": "#93c5fd"},
    "crimson_exec": {"grad": "linear-gradient(135deg, #450a0a 0%, #7f1d1d 60%, #b91c1c 100%)", "accent": "#b91c1c", "badge": "#fecaca"},
    "royal_violet": {"grad": "linear-gradient(135deg, #2e1065 0%, #4c1d95 60%, #6d28d9 100%)", "accent": "#6d28d9", "badge": "#ddd6fe"},
    "amber_gold": {"grad": "linear-gradient(135deg, #451a03 0%, #92400e 60%, #d97706 100%)", "accent": "#b45309", "badge": "#fef08a"},
}


def _path_to_data_uri(path_str: str) -> str:
    p = Path(path_str.strip()) if path_str else None
    if not p or not p.is_file():
        return ""
    import base64

    ext = p.suffix.lower().lstrip(".") or "png"
    mime = "image/jpeg" if ext in {"jpg", "jpeg"} else f"image/{ext}"
    return f"data:{mime};base64,{base64.b64encode(p.read_bytes()).decode('ascii')}"


def render_magazine_html(
    *,
    doc_kind: str,
    title: str,
    subtitle: str,
    executive_summary: str,
    key_takeaways: list[str],
    sections: list[dict[str, Any]],
    images: list[dict[str, Any]],
    references: list[str],
    comparison_table: dict[str, Any] | None = None,
    theme: str = "ocean_navy",
) -> str:
    """Build a polished, print-ready magazine HTML document with section-matched visuals."""
    date_str = datetime.now().strftime("%B %d, %Y")
    esc = html.escape
    pal = _PDF_THEMES.get(theme, _PDF_THEMES["ocean_navy"])

    used_paths: set[str] = set()
    hero_photo_html = ""
    section_photos = list(images)
    if section_photos:
        hero = section_photos.pop(0)
        hero_src = hero.get("data_uri") or _path_to_data_uri(str(hero.get("path") or ""))
        if hero_src:
            if hero.get("path"):
                used_paths.add(str(hero["path"]))
            hero_photo_html = f"""
            <figure class="hero-figure">
              <img src="{hero_src}" alt="{esc(hero.get('caption', title))}" />
              <figcaption>{esc(hero.get('caption', title))}</figcaption>
            </figure>
            """

    takeaways_html = ""
    if key_takeaways:
        items = "".join(f"<li>{esc(str(k))}</li>" for k in key_takeaways if str(k).strip())
        takeaways_html = f"""
        <div class="takeaways-box">
          <div class="box-label">KEY INSIGHTS</div>
          <ul>{items}</ul>
        </div>
        """

    exec_html = ""
    if executive_summary.strip():
        exec_html = f"""
        <section class="summary-card">
          <div class="box-label">EXECUTIVE OVERVIEW</div>
          <p>{esc(executive_summary.strip())}</p>
          {takeaways_html}
        </section>
        """

    sections_html_parts: list[str] = []
    for idx, sec in enumerate(sections, start=1):
        heading = esc(str(sec.get("heading") or f"Section {idx}"))
        paras = "".join(
            f"<p>{esc(str(p).strip())}</p>"
            for p in sec.get("paragraphs", [])
            if str(p).strip()
        )
        bullets = [str(b).strip() for b in sec.get("bullets", []) if str(b).strip()]
        bullets_html = ""
        if bullets:
            bullets_html = "<ul>" + "".join(f"<li>{esc(b)}</li>" for b in bullets) + "</ul>"

        metrics = [m for m in (sec.get("metrics") or []) if isinstance(m, dict) and m.get("label") and m.get("value")]
        metrics_html = ""
        if metrics:
            cards = "".join(
                f'<div style="flex:1;min-width:120px;background:#f8fafc;border:1px solid #cbd5e1;border-top:3px solid {pal["accent"]};border-radius:8px;padding:8px 10px;">'
                f'<div style="font-size:8pt;color:#64748b;text-transform:uppercase;">{esc(str(m["label"]))}</div>'
                f'<div style="font-size:13pt;font-weight:700;color:#0f172a;">{esc(str(m["value"]))}</div>'
                f"</div>"
                for m in metrics[:4]
            )
            metrics_html = f'<div style="display:flex;gap:10px;margin:10px 0 12px 0;">{cards}</div>'

        photo_html = ""
        sec_path = str(sec.get("image_path") or "").strip()
        p_src = str(sec.get("image_data_uri") or "").strip() or _path_to_data_uri(sec_path)
        p_cap = str(sec.get("image_query") or heading)
        if p_src:
            if sec_path:
                used_paths.add(sec_path)
            photo_html = f"""
            <figure class="inline-figure">
              <img src="{p_src}" alt="{esc(p_cap)}" />
              <figcaption>{esc(p_cap)}</figcaption>
            </figure>
            """
        elif section_photos and idx % 2 == 1:
            while section_photos and str(section_photos[0].get("path") or "") in used_paths:
                section_photos.pop(0)
            if section_photos:
                photo = section_photos.pop(0)
                fb_src = photo.get("data_uri") or _path_to_data_uri(str(photo.get("path") or ""))
                if fb_src:
                    if photo.get("path"):
                        used_paths.add(str(photo["path"]))
                    photo_html = f"""
                    <figure class="inline-figure">
                      <img src="{fb_src}" alt="{esc(photo.get('caption', heading))}" />
                      <figcaption>{esc(photo.get('caption', heading))}</figcaption>
                    </figure>
                    """

        chart_html = ""
        c_src = str(sec.get("chart_data_uri") or "").strip() or _path_to_data_uri(str(sec.get("chart_path") or ""))
        if c_src:
            c_cap = str(sec.get("chart_title") or f"{heading} Metrics")
            chart_html = f"""
            <figure class="inline-figure">
              <img src="{c_src}" alt="{esc(c_cap)}" />
              <figcaption>{esc(c_cap)}</figcaption>
            </figure>
            """

        sections_html_parts.append(
            f"""
            <section class="content-section">
              <h2><span class="sec-num">{idx:02d}</span> {heading}</h2>
              {metrics_html}
              {paras}
              {bullets_html}
              {photo_html}
              {chart_html}
            </section>
            """
        )

    # Render any remaining unused photos cleanly in a visual gallery strip
    remaining_photos = [p for p in section_photos if str(p.get("path") or "") not in used_paths]
    if remaining_photos:
        gallery_cards = []
        for photo in remaining_photos:
            p_src = photo.get("data_uri") or _path_to_data_uri(str(photo.get("path") or ""))
            if p_src:
                gallery_cards.append(
                    f"""
                    <figure class="gallery-item">
                      <img src="{p_src}" alt="{esc(photo.get('caption', 'Visual'))}" />
                      <figcaption>{esc(photo.get('caption', 'Visual'))}</figcaption>
                    </figure>
                    """
                )
        if gallery_cards:
            sections_html_parts.append(
                f"""
                <section class="content-section">
                  <h2><span class="sec-num">IMG</span> Visual Highlights</h2>
                  <div class="gallery-grid">{"".join(gallery_cards)}</div>
                </section>
                """
            )

    table_html = ""
    if comparison_table and isinstance(comparison_table.get("headers"), list) and isinstance(comparison_table.get("rows"), list):
        ths = "".join(f"<th>{esc(str(h))}</th>" for h in comparison_table["headers"])
        trs = []
        for row in comparison_table["rows"]:
            if isinstance(row, list):
                tds = "".join(f"<td>{esc(str(c))}</td>" for c in row)
                trs.append(f"<tr>{tds}</tr>")
        if ths and trs:
            table_title = esc(str(comparison_table.get("title") or "Comparative Summary"))
            table_html = f"""
            <section class="content-section">
              <h2><span class="sec-num">TBL</span> {table_title}</h2>
              <table>
                <thead><tr>{ths}</tr></thead>
                <tbody>{"".join(trs)}</tbody>
              </table>
            </section>
            """

    refs_html = ""
    if references:
        ref_items = "".join(f"<li>{esc(str(r))}</li>" for r in references)
        refs_html = f"""
        <section class="references-section">
          <h2><span class="sec-num">REF</span> Sources &amp; References</h2>
          <ol>{ref_items}</ol>
        </section>
        """

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <title>{esc(title)}</title>
  <style>
    @page {{
      size: A4;
      margin: 18mm 16mm 18mm 16mm;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: "Inter", "Ubuntu", "Segoe UI", Arial, sans-serif;
      color: #1e293b;
      font-size: 10.5pt;
      line-height: 1.62;
      background: #ffffff;
    }}
    .cover-banner {{
      background: {pal["grad"]};
      color: #ffffff;
      padding: 26px 28px;
      border-radius: 12px;
      margin-bottom: 18px;
    }}
    .badge-row {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 8.5pt;
      letter-spacing: 1.8px;
      text-transform: uppercase;
      color: {pal["badge"]};
      margin-bottom: 10px;
      font-weight: 700;
    }}
    h1 {{
      margin: 0 0 8px 0;
      font-size: 22pt;
      line-height: 1.22;
      font-weight: 800;
      color: #ffffff;
    }}
    .subtitle {{
      margin: 0;
      font-size: 11pt;
      color: #dbeafe;
      font-weight: 400;
    }}
    .hero-figure {{
      margin: 0 0 18px 0;
      border-radius: 10px;
      overflow: hidden;
      border: 1px solid #cbd5e1;
      background: #f8fafc;
      break-inside: avoid;
    }}
    .hero-figure img {{
      width: auto;
      max-width: 100%;
      max-height: 260px;
      margin: 0 auto;
      object-fit: contain;
      display: block;
    }}
    figcaption {{
      padding: 7px 12px;
      font-size: 8.8pt;
      color: #475569;
      background: #f8fafc;
      border-top: 1px solid #e2e8f0;
    }}
    .summary-card {{
      background: #f0f7ff;
      border-left: 4px solid #0284c7;
      border-radius: 8px;
      padding: 14px 18px;
      margin-bottom: 18px;
      break-inside: avoid;
    }}
    .box-label {{
      font-size: 8.5pt;
      font-weight: 700;
      letter-spacing: 1.4px;
      color: #0369a1;
      margin-bottom: 6px;
    }}
    .summary-card p {{
      margin: 0 0 8px 0;
    }}
    .takeaways-box ul {{
      margin: 6px 0 0 18px;
      padding: 0;
    }}
    .takeaways-box li {{
      margin-bottom: 4px;
      font-size: 9.8pt;
    }}
    .content-section {{
      margin-bottom: 18px;
    }}
    h2 {{
      font-size: 13.5pt;
      color: #0f172a;
      border-bottom: 2px solid #e2e8f0;
      padding-bottom: 5px;
      margin: 0 0 10px 0;
      display: flex;
      align-items: center;
      gap: 8px;
      break-after: avoid;
    }}
    .sec-num {{
      background: #0284c7;
      color: #ffffff;
      font-size: 8.5pt;
      font-weight: 700;
      padding: 2px 7px;
      border-radius: 4px;
      letter-spacing: 0.8px;
    }}
    p {{
      margin: 0 0 9px 0;
      text-align: justify;
    }}
    ul {{
      margin: 6px 0 10px 20px;
      padding: 0;
    }}
    li {{
      margin-bottom: 4px;
    }}
    .inline-figure {{
      margin: 12px 0;
      border-radius: 8px;
      overflow: hidden;
      border: 1px solid #cbd5e1;
      break-inside: avoid;
    }}
    .inline-figure img {{
      width: auto;
      max-width: 100%;
      max-height: 270px;
      margin: 0 auto;
      object-fit: contain;
      display: block;
    }}
    .gallery-grid {{
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 12px;
      margin-top: 8px;
    }}
    .gallery-item {{
      margin: 0;
      border: 1px solid #cbd5e1;
      border-radius: 8px;
      overflow: hidden;
      break-inside: avoid;
    }}
    .gallery-item img {{
      width: 100%;
      height: 150px;
      object-fit: cover;
      display: block;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      margin: 10px 0;
      font-size: 9.5pt;
      break-inside: avoid;
    }}
    th {{
      background: #0b3b66;
      color: #ffffff;
      text-align: left;
      padding: 8px 10px;
    }}
    td {{
      border: 1px solid #cbd5e1;
      padding: 7px 10px;
    }}
    tr:nth-child(even) td {{
      background: #f8fafc;
    }}
    .references-section {{
      margin-top: 16px;
      padding-top: 8px;
      border-top: 1px solid #cbd5e1;
      font-size: 9pt;
      color: #475569;
    }}
    .references-section ol {{
      margin: 6px 0 0 18px;
      padding: 0;
    }}
  </style>
</head>
<body>
  <header class="cover-banner">
    <div class="badge-row">
      <span>P.A.R.A.D.O.X // {esc(doc_kind.upper())}</span>
      <span>{esc(date_str)}</span>
    </div>
    <h1>{esc(title)}</h1>
    <p class="subtitle">{esc(subtitle)}</p>
  </header>
  {hero_photo_html}
  {exec_html}
  {"".join(sections_html_parts)}
  {table_html}
  {refs_html}
</body>
</html>"""


async def render_pdf_from_html(html_content: str, output_path: Path, title: str = "PARADOX Report") -> bool:
    """Render HTML/CSS to a crisp A4 PDF via Playwright Google Chrome."""
    chrome = find_chrome_executable()
    if not chrome:
        return False
    try:
        from playwright.async_api import async_playwright

        output_path.parent.mkdir(parents=True, exist_ok=True)
        async with async_playwright() as p:
            browser = await p.chromium.launch(
                executable_path=chrome,
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
            try:
                page = await browser.new_page()
                await page.set_content(html_content, wait_until="load")
                header_tpl = (
                    f"<div style='font-size:7.5pt;color:#64748b;width:100%;padding:0 16mm;'>"
                    f"{html.escape(title)}</div>"
                )
                footer_tpl = (
                    "<div style='font-size:7.5pt;color:#64748b;width:100%;text-align:right;padding:0 16mm;'>"
                    "Page <span class='pageNumber'></span> of <span class='totalPages'></span></div>"
                )
                await page.pdf(
                    path=str(output_path),
                    format="A4",
                    print_background=True,
                    display_header_footer=True,
                    header_template=header_tpl,
                    footer_template=footer_tpl,
                    margin={"top": "18mm", "bottom": "18mm", "left": "14mm", "right": "14mm"},
                )
                return output_path.exists() and output_path.stat().st_size > 0
            finally:
                await browser.close()
    except Exception as exc:
        logger.warning("Playwright PDF rendering failed: %s", exc)
        return False


def render_reference_sheet_html(
    *,
    title: str,
    subtitle: str,
    sections: list[dict[str, Any]],
    comparison_table: dict[str, Any] | None = None,
    references: list[str] = (),
) -> str:
    """Build a crisp, minimalist technical reference-sheet / cheatsheet HTML document."""
    esc = html.escape
    sec_blocks: list[str] = []
    for sec in sections:
        heading = esc(str(sec.get("heading") or "Section"))
        paras = "".join(f"<p>{esc(str(p).strip())}</p>" for p in sec.get("paragraphs", []) if str(p).strip())
        bullets = [str(b).strip() for b in sec.get("bullets", []) if str(b).strip()]
        callout_html = ""
        if bullets:
            items = "".join(f"<li>{esc(b)}</li>" for b in bullets)
            callout_html = f'<div class="callout-box"><ul>{items}</ul></div>'
        sec_blocks.append(f"<h2>{heading}</h2>{paras}{callout_html}")

    tbl_html = ""
    if comparison_table and isinstance(comparison_table.get("headers"), list) and isinstance(comparison_table.get("rows"), list):
        ths = "".join(f"<th>{esc(str(h))}</th>" for h in comparison_table["headers"])
        trs = "".join(
            "<tr>" + "".join(f"<td>{esc(str(c))}</td>" for c in r) + "</tr>"
            for r in comparison_table["rows"]
            if isinstance(r, list)
        )
        if ths and trs:
            t_title = esc(str(comparison_table.get("title") or "Quick Comparison"))
            tbl_html = f"<h2>{t_title}</h2><table><thead><tr>{ths}</tr></thead><tbody>{trs}</tbody></table>"

    refs_html = ""
    if references:
        refs_html = "<h2>References</h2><ol class='refs'>" + "".join(f"<li>{esc(str(r))}</li>" for r in references) + "</ol>"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<title>{esc(title)}</title>
<style>
  @page {{ size: A4; margin: 16mm 16mm 16mm 16mm; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: "Inter", "Ubuntu", Arial, sans-serif; color: #111827; font-size: 10pt; line-height: 1.55; background: #fff; }}
  .ref-header {{ border-bottom: 2.5px solid #2563eb; padding-bottom: 8px; margin-bottom: 12px; }}
  h1 {{ margin: 0 0 6px 0; font-size: 20pt; color: #0f172a; font-weight: 800; }}
  .sub {{ margin: 0 0 14px 0; color: #475569; font-size: 10pt; }}
  h2 {{ margin: 16px 0 8px 0; font-size: 13pt; color: #1d4ed8; font-weight: 700; break-after: avoid; }}
  p {{ margin: 0 0 8px 0; }}
  .callout-box {{ background: #f1f5f9; border-left: 4px solid #2563eb; border-radius: 4px; padding: 10px 14px; margin: 8px 0 12px 0; break-inside: avoid; }}
  ul {{ margin: 0; padding-left: 18px; }}
  li {{ margin-bottom: 4px; }}
  table {{ width: 100%; border-collapse: collapse; margin: 8px 0 14px 0; font-size: 9.2pt; break-inside: avoid; }}
  th {{ background: #f1f5f9; color: #0f172a; text-align: left; padding: 7px 9px; border: 1px solid #cbd5e1; font-weight: 700; }}
  td {{ padding: 6px 9px; border: 1px solid #cbd5e1; vertical-align: top; }}
  .refs {{ padding-left: 18px; font-size: 8.8pt; color: #475569; }}
</style>
</head>
<body>
  <div class="ref-header"><h1>{esc(title)}</h1></div>
  <p class="sub">{esc(subtitle)}</p>
  {tbl_html}
  {''.join(sec_blocks)}
  {refs_html}
</body>
</html>"""
