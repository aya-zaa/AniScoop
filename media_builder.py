from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from playwright.sync_api import sync_playwright

BASE_DIR = Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "out_slides"

NEWS_RULES: dict[str, dict[str, str]] = {
    "poster": {"badge": "بوستر رسمي", "accent": "#e11d48"},
    "delay": {"badge": "تأجيل رسمي", "accent": "#d97706"},
    "cast": {"badge": "طاقم العمل", "accent": "#2563eb"},
    "episode": {"badge": "حلقة اليوم", "accent": "#7c3aed"},
    "rumor": {"badge": "غير مؤكد", "accent": "#475569"},
    "breaking": {"badge": "عاجل", "accent": "#dc2626"},
    "urgent": {"badge": "خبر عاجل", "accent": "#dc2626"},
}

POPULAR_ANIME: set[str] = {
    "one piece",
    "jujutsu kaisen",
    "attack on titan",
    "demon slayer",
    "chainsaw man",
    "naruto",
    "boruto",
    "bleach",
    "solo leveling",
    "frieren",
    "dragon ball",
    "my hero academia",
    "hunter x hunter",
    "spy x family",
    "vinland saga",
    "dandadan",
    "blue lock",
    "tokyo ghoul",
    "ون بيس",
    "جوجوتسو كايسن",
    "هجوم العمالقة",
    "قاتل الشياطين",
    "رجل المنشار",
    "ناروتو",
    "بليتش",
    "سولو ليفلينغ",
    "فريرين",
    "دراغون بول",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"}


def is_valid_image(img: str | None) -> bool:
    """يتحقق أن مسار الصورة أو رابطها صالح وقابل للاستخدام."""
    if not img or not isinstance(img, str):
        return False

    value = img.strip()
    if not value:
        return False

    if value.startswith("data:image/"):
        return True

    if value.startswith(("http://", "https://")):
        parsed = urlparse(value)
        if not parsed.netloc:
            return False
        path_ext = Path(parsed.path).suffix.lower()
        return path_ext in IMAGE_EXTS or path_ext == ""

    candidate = Path(value)
    if not candidate.is_absolute():
        candidate = BASE_DIR / candidate
    return candidate.is_file() and candidate.stat().st_size > 0


def is_public_image_ready(url: str | None, timeout: int = 10) -> bool:
    """يتحقق أن الرابط العام متاح فعلاً ويعيد صورة صالحة (200 + image/*)."""
    if not url or not isinstance(url, str):
        return False
    u = url.strip()
    if not u.startswith(("http://", "https://")):
        return False
    try:
        r = requests.get(
            u,
            stream=True,
            timeout=timeout,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        ctype = (r.headers.get("Content-Type") or "").lower()
        ok = r.status_code == 200 and ctype.startswith("image/")
        r.close()
        return ok
    except Exception:
        return False


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def is_high_priority_news(news: dict[str, Any]) -> bool:
    """يحدد إذا كان الخبر يستثنى من شرط الصورتين (عاجل/مهم جداً أو أنمي مشهور)."""
    if bool(news.get("is_breaking")) or bool(news.get("is_urgent")) or bool(news.get("is_popular")):
        return True

    news_type = _normalize_text(str(news.get("type", "")))
    if news_type in {"breaking", "urgent", "emergency", "عاجل"}:
        return True

    combined = " ".join(
        [
            str(news.get("anime", "")),
            str(news.get("title", "")),
            str(news.get("meta", "")),
        ]
    )
    normalized = _normalize_text(combined)
    return any(name in normalized for name in POPULAR_ANIME)


def build_carousel_payload(news: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    title = str(news.get("title", "")).strip()
    if not title:
        raise ValueError("عنوان الخبر مطلوب.")

    news_type = _normalize_text(str(news.get("type", "poster")))
    rule = NEWS_RULES.get(news_type, NEWS_RULES["poster"])

    is_breaking = bool(news.get("is_breaking")) or bool(news.get("is_urgent")) or news_type in {
        "breaking",
        "urgent",
        "عاجل",
    }
    accent = "#dc2626" if is_breaking else str(news.get("accent") or rule["accent"])
    badge = str(news.get("badge") or ("عاجل" if is_breaking else rule["badge"]))

    raw_image = news.get("image")
    has_raw = is_valid_image(raw_image)

    cover_slide: dict[str, Any] = {
        "index": 1,
        "kind": "cover",
        "badge": badge,
        "accent": accent,
        "title": title,
        "meta": str(news.get("meta", "")).strip(),
        "image": raw_image.strip() if has_raw and isinstance(raw_image, str) else "",
        "solo_mode": not has_raw,
    }

    if has_raw and isinstance(raw_image, str):
        clean_raw = raw_image.strip()
        slides: list[dict[str, Any]] = [
            cover_slide,
            {
                "index": 2,
                "kind": "raw",
                "image": clean_raw,
            },
        ]

        extras = news.get("extra_slides") or []
        next_index = 3
        for extra in extras:
            if not isinstance(extra, dict):
                continue
            extra_title = str(extra.get("title", "")).strip()
            extra_img = extra.get("image")
            valid_extra_img = (
                extra_img.strip()
                if is_valid_image(extra_img) and isinstance(extra_img, str)
                else clean_raw
            )
            if not extra_title and not is_valid_image(extra_img):
                continue
            slides.append(
                {
                    "index": next_index,
                    "kind": "extra",
                    "badge": str(extra.get("badge") or badge),
                    "accent": accent,
                    "title": extra_title or title,
                    "meta": str(extra.get("meta", "")).strip(),
                    "image": valid_extra_img,
                }
            )
            next_index += 1

        if len(slides) < 2:
            raise ValueError("تعذر بناء شريحتين على الأقل.")
        return slides, "carousel"

    if is_high_priority_news(news):
        return [cover_slide], "solo_cover"

    raise ValueError("لا توجد صورة خام صالحة والخبر ليس عاجلاً ولا لأنمي مشهور.")


def _inject_payload_into_preview(
    html_template: str,
    slides: list[dict[str, Any]],
    mode: str,
    base_dir: Path | None = None,
) -> str:
    root_dir = Path(base_dir) if base_dir else BASE_DIR
    base_href = root_dir.as_uri().rstrip("/") + "/"
    logo_uri = (root_dir / "assets" / "pictures" / "aniscoop_noB.png").as_uri()
    payload_json = json.dumps({"slides": slides, "mode": mode, "logo_uri": logo_uri}, ensure_ascii=False)

    base_tag = f'<base href="{base_href}">'
    if "<head>" in html_template and "<base " not in html_template:
        html_template = html_template.replace("<head>", f"<head>\n    {base_tag}", 1)
    elif "<head " in html_template and "<base " not in html_template:
        html_template = re.sub(r"(<head[^>]*>)", rf"\1\n    {base_tag}", html_template, count=1)

    style_fix = """
    <style>
      .top-bar {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 28px;
      }
      .logo {
        object-fit: contain;
        height: 185px;
        max-height: 200px;
        width: auto;
        max-width: 460px;
        display: block;
        filter: drop-shadow(0 4px 12px rgba(0, 0, 0, 0.55));
      }
      .cover-bg {
        filter: none !important;
        opacity: 1 !important;
        background-size: cover !important;
        background-position: center !important;
      }
      .cover-overlay {
        backdrop-filter: none !important;
        background: linear-gradient(
          to top,
          rgba(10, 12, 18, 0.94) 0%,
          rgba(10, 12, 18, 0.42) 55%,
          rgba(10, 12, 18, 0.28) 100%
        );
      }
      .raw-box {
        width: 100%;
        height: 100%;
        display: flex;
        align-items: center;
        justify-content: center;
        background: #0b0d12;
      }
      .raw-box img {
        width: 100%;
        height: 100%;
        object-fit: cover;
        display: block;
      }
    </style>
    """
    script = f"""
    {style_fix}
    <script>
      window.addEventListener('DOMContentLoaded', () => {{
        const exportData = {payload_json};
        const slides = exportData.slides || [];
        const logoSrc = exportData.logo_uri || './assets/pictures/aniscoop_noB.png';
        const grid = document.getElementById('grid');
        const controls = document.getElementById('controls');
        if (controls) controls.style.display = 'none';
        if (!grid) return;

        const html = slides.map((s) => {{
          if (s.kind === 'raw') {{
            return `
              <div class="slide-wrap">
                <div class="slide" data-kind="raw">
                  <div class="raw-box">
                    <img src="${{s.image}}" alt="Raw" onerror="this.style.display='none'" />
                  </div>
                </div>
              </div>
            `;
          }}
          const bgStyle = s.image ? `background-image: url('${{s.image}}');` : '';
          const soloClass = s.solo_mode ? ' solo-cover' : '';
          const titleSize = (s.title || '').length > 55 ? '60px' : '76px';
          return `
            <div class="slide-wrap">
              <div class="slide${{soloClass}}" data-kind="${{s.kind}}">
                <div class="cover-bg" style="${{bgStyle}}"></div>
                <div class="cover-overlay">
                  <div class="top-bar">
                    <img class="logo" src="${{logoSrc}}" alt="AniScoop" onerror="this.style.display='none'" />
                    <div class="badge" style="background:${{s.accent || '#e11d48'}}">${{s.badge || ''}}</div>
                  </div>
                  <div>
                    <h1 class="title" style="font-size:${{titleSize}}">${{s.title || ''}}</h1>
                    <p class="meta">${{s.meta || ''}}</p>
                  </div>
                </div>
              </div>
            </div>
          `;
        }}).join('');

        grid.innerHTML = html;
      }});
    </script>
    """
    if "</body>" in html_template:
        return html_template.replace("</body>", script + "\n</body>", 1)
    return html_template + script


def export_slides_png(
    news: dict[str, Any],
    out_dir: Path | None = None,
    preview_path: Path | None = None,
) -> tuple[list[Path], str]:
    """يصدّر صور الخبر بصيغة PNG عالية الوضوح بالترتيب الصحيح."""
    target_dir = Path(out_dir) if out_dir else OUT_DIR
    target_dir.mkdir(parents=True, exist_ok=True)

    template_file = Path(preview_path) if preview_path else (BASE_DIR / "preview.html")
    if not template_file.is_file():
        raise FileNotFoundError(f"ملف القالب غير موجود: {template_file}")

    slides, mode = build_carousel_payload(news)
    html_template = template_file.read_text(encoding="utf-8")
    rendered_html = _inject_payload_into_preview(html_template, slides, mode, base_dir=BASE_DIR)

    temp_html = target_dir / "_render_temp.html"
    temp_html.write_text(rendered_html, encoding="utf-8")

    exported: list[Path] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page(viewport={"width": 1280, "height": 1280}, device_scale_factor=2)
            page.goto(temp_html.as_uri(), wait_until="networkidle", timeout=30000)
            page.wait_for_timeout(1200)

            locators = page.locator(".slide")
            count = locators.count()
            if count != len(slides):
                raise RuntimeError(f"عدد الشرائح المرسومة ({count}) لا يطابق المتوقع ({len(slides)}).")

            for idx, slide in enumerate(slides):
                filename = f"{int(slide['index']):02d}_{slide['kind']}.png"
                out_path = target_dir / filename
                locators.nth(idx).screenshot(path=str(out_path))
                exported.append(out_path)

            browser.close()
    finally:
        temp_html.unlink(missing_ok=True)

    if mode == "carousel" and len(exported) < 2:
        raise RuntimeError("فشل تصدير الكاروسيل: المطلوب صورتان على الأقل.")
    if mode == "solo_cover" and len(exported) != 1:
        raise RuntimeError("فشل تصدير الغلاف المنفرد.")

    return exported, mode