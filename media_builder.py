"""AniScoop slide builder — designed Instagram/Telegram carousels.

Renders 1080x1350 (4:5 portrait) JPEG slides with Pillow:
  1. Cover slide  — full-bleed cropped image + headline title over a gradient.
  2. Full slide   — the complete image (poster/visual) shown uncropped.
  3. Details slide (optional, by topic) — key facts on a designed background.

A carousel always has at least two slides. JPEG (not PNG) is used because
Instagram's Graph API only officially accepts JPEG for feed/carousel media.
Arabic text shaping/RTL is handled by Pillow's libraqm support.
"""

from __future__ import annotations

import io
import logging
import math
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps

logger = logging.getLogger("AniScoop.Media")

BASE_DIR = Path(__file__).resolve().parent
OUT_DIR = BASE_DIR / "out_slides"
ASSETS_DIR = BASE_DIR / "assets"
LOGO_PATH = ASSETS_DIR / "pictures" / "aniscoop_noB.png"
FONTS_DIR = ASSETS_DIR / "fonts"

SLIDE_W, SLIDE_H = 1080, 1350  # 4:5 — Instagram portrait feed optimum
JPEG_QUALITY = 94
INK = (10, 12, 18)
PAPER = (255, 255, 255)
MUTED = (203, 213, 225)
BRAND_PINK = (225, 29, 72)

NEWS_RULES: dict[str, dict[str, str]] = {
    "poster": {"badge": "بوستر رسمي", "accent": "#e11d48"},
    "season": {"badge": "موسم جديد", "accent": "#db2777"},
    "movie": {"badge": "فيلم أنمي", "accent": "#9333ea"},
    "trailer": {"badge": "عرض تشويقي", "accent": "#e11d48"},
    "delay": {"badge": "تأجيل رسمي", "accent": "#d97706"},
    "cast": {"badge": "طاقم العمل", "accent": "#2563eb"},
    "episode": {"badge": "حلقة جديدة", "accent": "#7c3aed"},
    "manga": {"badge": "أخبار المانغا", "accent": "#059669"},
    "award": {"badge": "جوائز وأرقام", "accent": "#ca8a04"},
    "announcement": {"badge": "إعلان رسمي", "accent": "#0891b2"},
    "rumor": {"badge": "غير مؤكد", "accent": "#475569"},
    "breaking": {"badge": "عاجل", "accent": "#dc2626"},
    "urgent": {"badge": "خبر عاجل", "accent": "#dc2626"},
}

# Franchises the Arabic audience consistently follows. Used only as a
# popularity signal for prioritisation — never as a hard publish filter.
POPULAR_ANIME: set[str] = {
    "one piece", "jujutsu kaisen", "attack on titan", "shingeki no kyojin",
    "demon slayer", "kimetsu no yaiba", "chainsaw man", "naruto", "boruto",
    "bleach", "solo leveling", "frieren", "dragon ball", "my hero academia",
    "boku no hero academia", "hunter x hunter", "spy x family",
    "vinland saga", "dandadan", "blue lock", "tokyo ghoul",
    "one punch man", "mob psycho", "black clover", "fairy tail",
    "re:zero", "mushoku tensei", "kaiju no. 8", "kaiju no 8",
    "sakamoto days", "gachiakuta", "the apothecary diaries",
    "witch hat atelier", "kagurabachi", "wind breaker", "blue box",
    "oshi no ko", "cyberpunk edgerunners",
    "fullmetal alchemist", "death note", "berserk", "vagabond",
    # Spacetoon-era nostalgia with a huge Arabic audience.
    "captain tsubasa", "grendizer", "ufo robot grendizer",
    "detective conan", "case closed", "slam dunk", "digimon",
    "that time i got reincarnated as a slime", "tensei shitara slime",
    "tower of god", "omniscient reader",
    "ون بيس", "جوجوتسو كايسن", "هجوم العمالقة", "قاتل الشياطين",
    "رجل المنشار", "ناروتو", "بليتش", "سولو ليفلينغ", "فريرين",
    "دراغون بول", "هنتر", "بلو لوك", "داندادان", "كايجو",
    "كابتن ماجد", "غرندايزر", "المحقق كونان", "سلام دانك", "ديجيمون",
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
_UA = {"User-Agent": "Mozilla/5.0 (AniScoop media fetcher)"}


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
    """يتحقق أن الرابط العام متاح فعلاً ويعيد صورة صالحة لإنستغرام."""
    if not url or not isinstance(url, str):
        return False
    u = url.strip()
    if not u.startswith(("http://", "https://")):
        return False
    try:
        r = requests.get(u, stream=True, timeout=timeout, headers=_UA)
        ctype = (r.headers.get("Content-Type") or "").lower()
        ok = r.status_code == 200 and ctype.startswith("image/")
        r.close()
        return ok
    except Exception:
        return False


def upgrade_image_url(url: str) -> str:
    """Best-effort upgrade of a thumbnail URL to its full-size original.

    Callers fall back to the original if the upgraded one fails or is
    smaller (see load_image). Covers Anime News Network thumbnails,
    WordPress ``-300x200`` suffixes, and common CDN resize parameters.
    """
    if not url or not url.startswith(("http://", "https://")):
        return url
    upgraded = re.sub(r"/thumbnails/[^/]+/", "/", url)
    upgraded = re.sub(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp)(?:\?|$))", "",
                      upgraded, flags=re.I)
    if "?" in upgraded:
        base, query = upgraded.split("?", 1)
        kept = [p for p in query.split("&")
                if p and not re.match(r"(?i)(w|h|width|height|resize|fit|crop|quality|q)=", p)]
        upgraded = base + ("?" + "&".join(kept) if kept else "")
    return upgraded


def _download_image(url: str, timeout: int = 20) -> Image.Image | None:
    try:
        r = requests.get(url, timeout=timeout, headers=_UA)
        r.raise_for_status()
        if len(r.content) < 3000 or len(r.content) > 15 * 1024 * 1024:
            return None
        img = Image.open(io.BytesIO(r.content))
        if img.width * img.height > 40_000_000:
            return None
        img.load()
        return ImageOps.exif_transpose(img).convert("RGB")
    except Exception as e:
        logger.debug("Image download failed (%s): %s", url[:120], e)
        return None


def load_image(source: str | None, exact: bool = False) -> Image.Image | None:
    """Load an image from a URL or local path, preferring the largest variant."""
    if not source or not isinstance(source, str):
        return None
    source = source.strip()
    if source.startswith(("http://", "https://")):
        candidates = []
        if not exact:
            upgraded = upgrade_image_url(source)
            if upgraded != source:
                candidates.append(upgraded)
        candidates.append(source)
        best: Image.Image | None = None
        for url in candidates:
            img = _download_image(url)
            if img and (best is None or img.width * img.height > best.width * best.height):
                best = img
            if best is not None and best.width >= 1000:
                break
        return best
    path = Path(source)
    if not path.is_absolute():
        path = BASE_DIR / path
    try:
        img = Image.open(path)
        img.load()
        return ImageOps.exif_transpose(img).convert("RGB")
    except Exception:
        return None


def probe_image_size(url: str) -> tuple[int, int]:
    img = load_image(url)
    return img.size if img else (0, 0)


def _normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip().lower())


def matched_popular_anime(text: str) -> str | None:
    normalized = _normalize_text(text)
    for name in POPULAR_ANIME:
        if name in normalized:
            return name
    return None


def is_high_priority_news(news: dict[str, Any]) -> bool:
    """خبر عاجل أو يخص أنمي مشهوراً جداً."""
    if bool(news.get("is_breaking")) or bool(news.get("is_urgent")) or bool(news.get("is_popular")):
        return True
    if _normalize_text(str(news.get("type", ""))) in {"breaking", "urgent", "emergency", "عاجل"}:
        return True
    combined = " ".join(str(news.get(k, "")) for k in
                        ("anime", "title", "title_en", "title_ar", "meta"))
    return matched_popular_anime(combined) is not None


_TERM_FIXES = [
    (r"المقطورات", "الإعلانات الترويجية"),
    (r"المقطورة", "الإعلان الترويجي"),
    (r"مقطورات", "إعلانات ترويجية"),
    (r"مقطورة", "إعلان ترويجي"),
    (r"إعلان الإعلان الترويجي", "الإعلان الترويجي"),
    (r"(الإعلان الترويجي) الجديدة", r"\1 الجديد"),
    (r"(إعلان ترويجي) جديدة", r"\1 جديد"),
    (r"(الإعلان الترويجي الجديد) أُطلقت", r"\1 أُطلق"),
    (r"طاقم الصوت", "طاقم الأداء الصوتي"),
    (r"تاريخ الهواء", "موعد العرض"),
]


def fix_arabic_terms(text: Any) -> str:
    """Correct literal mistranslations in any text drawn on a slide,
    whatever path produced it (cover title, badge, meta, details)."""
    out = str(text or "")
    for pattern, repl in _TERM_FIXES:
        out = re.sub(pattern, repl, out)
    return out


def _clean_details(details: Any) -> list[str]:
    if not isinstance(details, (list, tuple)):
        return []
    out = []
    for d in details:
        text = fix_arabic_terms(re.sub(r"\s+", " ", str(d)).strip(" •-–—"))
        if text:
            out.append(text[:140])
    return out[:5]


def build_carousel_payload(news: dict[str, Any]) -> tuple[list[dict[str, Any]], str]:
    """Always at least two slides: cover + full image (or details)."""
    title = fix_arabic_terms(str(news.get("title", "")).strip())
    if not title:
        raise ValueError("عنوان الخبر مطلوب.")
    news_type = _normalize_text(str(news.get("type", "poster"))) or "poster"
    rule = NEWS_RULES.get(news_type, NEWS_RULES["announcement"])
    is_breaking = bool(news.get("is_breaking")) or bool(news.get("is_urgent")) \
        or news_type in {"breaking", "urgent", "عاجل"}
    accent = "#dc2626" if is_breaking else str(news.get("accent") or rule["accent"])
    badge = fix_arabic_terms(str(news.get("badge") or ("عاجل" if is_breaking else rule["badge"])))
    raw_image = news.get("image")
    image = raw_image.strip() if is_valid_image(raw_image) and isinstance(raw_image, str) else ""
    details = _clean_details(news.get("details"))
    meta = fix_arabic_terms(str(news.get("meta", "")).strip())

    slides: list[dict[str, Any]] = [
        {"index": 1, "kind": "cover", "badge": badge, "accent": accent,
         "title": title, "meta": meta, "image": image},
        {"index": 2, "kind": "full" if image else "details",
         "badge": "الصورة كاملة" if image else "أهم التفاصيل",
         "accent": accent, "title": title, "meta": meta,
         "image": image, "details": details},
    ]
    if image and len(details) >= 2:
        slides.append({"index": 3, "kind": "details", "badge": "أهم التفاصيل",
                       "accent": accent, "title": title, "meta": meta,
                       "image": image, "details": details})
    for extra in news.get("extra_slides") or []:
        if not isinstance(extra, dict) or len(slides) >= 5:
            continue
        extra_title = fix_arabic_terms(str(extra.get("title", "")).strip())
        if not extra_title:
            continue
        slides.append({"index": len(slides) + 1, "kind": "details",
                       "badge": fix_arabic_terms(str(extra.get("badge") or badge)), "accent": accent,
                       "title": extra_title,
                       "meta": fix_arabic_terms(str(extra.get("meta", "")).strip()), "image": image,
                       "details": _clean_details(extra.get("details")) or [extra_title]})
    if len(slides) < 2:
        raise ValueError("تعذر بناء شريحتين على الأقل.")
    return slides, "carousel"


# --------------------------------------------------------------------------- #
# Drawing helpers
# --------------------------------------------------------------------------- #
def _font(size: int, weight: str = "ExtraBold") -> ImageFont.FreeTypeFont:
    for name in (f"Alexandria-{weight}.ttf", "Alexandria-Bold.ttf",
                 "Alexandria-Regular.ttf"):
        path = FONTS_DIR / name
        if path.is_file():
            return ImageFont.truetype(str(path), size)
    for fallback in ("/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
                     "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
        if Path(fallback).is_file():
            return ImageFont.truetype(fallback, size)
    return ImageFont.load_default(size=size)


def _hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = (value or "#e11d48").lstrip("#")
    try:
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore
    except Exception:
        return BRAND_PINK


def _text_width(draw, text, font) -> float:
    return draw.textlength(text, font=font, direction="rtl", language="ar")


def _wrap(draw, text, font, max_width, max_lines) -> list[str]:
    # Keep short Latin names ("Jujutsu Kaisen") together only while
    # the joined unit still fits; gluing a whole Latin title into
    # one "word" pushed it outside the slide.
    raw_words = text.split()
    words = []
    for word in raw_words:
        if words and re.fullmatch(r"[A-Za-z0-9:'.-]+", word) \
                and re.fullmatch(r"[A-Za-z0-9:'.-]+", words[-1].split()[-1]) \
                and _text_width(draw, f"{words[-1]} {word}", font) <= max_width:
            words[-1] = f"{words[-1]} {word}"
        else:
            words.append(word)
    # Split any single unit still wider than the slide, by chars.
    split_words = []
    for word in words:
        while _text_width(draw, word, font) > max_width and len(word) > 1:
            cut = max(1, int(len(word) * max_width /
                             max(1.0, _text_width(draw, word, font))))
            while cut > 1 and _text_width(draw, word[:cut], font) > max_width:
                cut -= 1
            split_words.append(word[:cut])
            word = word[cut:]
        split_words.append(word)
    lines, current = [], ""
    for word in split_words:
        trial = f"{current} {word}".strip()
        if current and _text_width(draw, trial, font) > max_width:
            lines.append(current)
            current = word
            if len(lines) >= max_lines:
                break
        else:
            current = trial
    if current and len(lines) < max_lines:
        lines.append(current)
    elif len(lines) >= max_lines and current:
        lines[-1] = lines[-1].rstrip(" .،") + "…"
    return lines


def _draw_rtl(draw, xy, text, font, fill, anchor="ra",
              stroke_width=0, stroke_fill=None) -> None:
    draw.text(xy, text, font=font, fill=fill, anchor=anchor,
              direction="rtl", language="ar",
              stroke_width=stroke_width, stroke_fill=stroke_fill)


def image_looks_meaningless(img: Image.Image | None) -> bool:
    """True for a distorted/blank picture that reads as broken.

    Local Pillow filter (no vision quota): rejects only the extreme
    combination measured on a real published failure — a thresholded
    near-binary, almost fully white, colourless, low-entropy image
    (Psyren: white .815, near-binary .893, saturation 0, entropy 2.3)
    versus normal artwork (Blue Box/Shanks: white <.02, entropy >7).
    Conditions are combined so a legitimate white manga page or pale
    poster alone is never rejected by one metric.
    """
    if img is None:
        return True
    try:
        small = img.convert("RGB").resize((128, 128))
        px = list(small.getdata())
        n = len(px)
        white = sum(1 for r, g, b in px if r > 242 and g > 242 and b > 242) / n
        binary = sum(
            1 for r, g, b in px
            if max(r, g, b) - min(r, g, b) < 12 and (r > 235 or r < 25)) / n
        mean_sat = sum(
            0 if max(p) == 0 else (max(p) - min(p)) / max(p) for p in px) / n
        hist = small.convert("L").histogram()
        entropy = -sum((c / n) * math.log2(c / n) for c in hist if c)
        return bool((binary > 0.75 and mean_sat < 0.03 and entropy < 3.5)
                    or (white > 0.80 and entropy < 3.5))
    except Exception:
        return False  # never let the cheap filter kill a good picture


def _saliency_map(img: Image.Image) -> Image.Image:
    """Edge density + saturation + local contrast, blurred (Pillow only)."""
    w, h = img.size
    sw, sh = 160, max(1, round(160 * h / w))
    small = img.convert("RGB").resize((sw, sh))
    gray = small.convert("L")
    edges = gray.filter(ImageFilter.FIND_EDGES).filter(
        ImageFilter.GaussianBlur(2))
    sat = Image.new("L", (sw, sh))
    sat.putdata([int(255 * (0 if max(p) == 0
                            else (max(p) - min(p)) / max(p)))
                 for p in small.getdata()])
    sat = sat.filter(ImageFilter.GaussianBlur(3))
    blur = gray.filter(ImageFilter.GaussianBlur(6))
    contrast = Image.new("L", (sw, sh))
    contrast.putdata([min(255, abs(a - b) * 3)
                      for a, b in zip(gray.getdata(), blur.getdata())])
    sal = Image.new("L", (sw, sh))
    sal.putdata([min(255, int(0.55 * e + 0.25 * s + 0.45 * c))
                 for e, s, c in zip(edges.getdata(), sat.getdata(),
                                    contrast.getdata())])
    return sal.filter(ImageFilter.GaussianBlur(4))


def _smart_crop_box(img: Image.Image, w: int, h: int,
                    focus_y: float = 0.30) -> tuple[int, int, int, int]:
    """Crop window around the subject, never blindly from the centre.

    Sliding window (integral image) maximising saliency, with a mild
    upper-area prior because the cover title covers the bottom ~35%.
    A centre crop cut the Blue Box girl at the frame edge; this keeps
    her whole. Falls back to the centre window on any failure.
    """
    ratio = w / h
    if img.width / img.height > ratio:
        cw, ch = int(img.height * ratio), img.height
    else:
        cw, ch = img.width, int(img.width / ratio)
    centre = ((img.width - cw) // 2,
              max(0, min(int((img.height - ch) * focus_y), img.height - ch)))
    try:
        sal = _saliency_map(img)
        sw, sh = sal.size
        scw = max(1, round(cw / img.width * sw))
        sch = max(1, round(ch / img.height * sh))
        if scw >= sw and sch >= sh:
            return (0, 0, img.width, img.height)
        px = list(sal.getdata())
        integ = [[0] * (sw + 1) for _ in range(sh + 1)]
        for y in range(sh):
            row = 0
            for x in range(sw):
                row += px[y * sw + x]
                integ[y + 1][x + 1] = integ[y][x + 1] + row

        def window_sum(x, y):
            return (integ[y + sch][x + scw] - integ[y][x + scw]
                    - integ[y + sch][x] + integ[y][x])

        best, best_xy = -1.0, centre
        for y in range(0, sh - sch + 1):
            for x in range(0, sw - scw + 1):
                cx, cy = (x + scw / 2) / sw, (y + sch / 2) / sh
                prior = (1.0 - 0.18 * abs(cy - 0.38)
                         - 0.08 * min(abs(cx - 1 / 3), abs(cx - 2 / 3)))
                score = window_sum(x, y) * prior
                if score > best:
                    best, best_xy = score, (x, y)
        left = max(0, min(round(best_xy[0] / sw * img.width),
                          img.width - cw))
        top = max(0, min(round(best_xy[1] / sh * img.height),
                         img.height - ch))
        return (left, top, left + cw, top + ch)
    except Exception:
        left, top = centre
        return (left, top, left + cw, top + ch)


def _cover_crop(img: Image.Image, w: int, h: int, focus_y: float = 0.30) -> Image.Image:
    box = _smart_crop_box(img, w, h, focus_y)
    return img.crop(box).resize((w, h), Image.LANCZOS)


def _enhance(img: Image.Image) -> Image.Image:
    img = ImageOps.autocontrast(img, cutoff=0.5)
    img = ImageEnhance.Color(img).enhance(1.06)
    return ImageEnhance.Sharpness(img).enhance(1.35)


def _gradient_overlay(base: Image.Image, top_alpha=90, bottom_alpha=242,
                      start=0.34) -> Image.Image:
    overlay = Image.new("L", (1, SLIDE_H), 0)
    px, start_y = overlay.load(), int(SLIDE_H * start)
    for y in range(SLIDE_H):
        a = int(top_alpha * (1 - y / 260)) if y < 260 else 0
        if y >= start_y:
            t = (y - start_y) / max(1, SLIDE_H - start_y)
            a = max(a, int(bottom_alpha * (t ** 1.35)))
        px[0, y] = a
    shade = Image.new("RGB", (SLIDE_W, SLIDE_H), INK)
    return Image.composite(shade, base, overlay.resize((SLIDE_W, SLIDE_H)))


_logo_cache: Image.Image | None = None


def _logo() -> Image.Image | None:
    global _logo_cache
    if _logo_cache is None and LOGO_PATH.is_file():
        try:
            logo = Image.open(LOGO_PATH).convert("RGBA")
            bbox = logo.getchannel("A").getbbox()
            _logo_cache = logo.crop(bbox) if bbox else logo
        except Exception:
            _logo_cache = None
    return _logo_cache


def _paste_logo_chip(canvas: Image.Image, x: int, y: int, height: int = 96) -> int:
    """Paste the transparent AniScoop logo as-is: no white capsule.

    A soft drop shadow from the logo's own alpha keeps it readable on
    bright artwork without covering the picture with a white pill.
    """
    logo = _logo()
    draw = ImageDraw.Draw(canvas, "RGBA")
    if logo is None:
        font = _font(44, "ExtraBold")
        draw.text((x, y + height // 2), "AniScoop", font=font,
                  fill=BRAND_PINK, anchor="lm",
                  stroke_width=2, stroke_fill=(0, 0, 0, 140))
        return int(draw.textlength("AniScoop", font=font))
    w = int(height * logo.width / logo.height)
    resized = logo.resize((w, height), Image.LANCZOS)
    shadow = Image.new("RGBA", resized.size, (0, 0, 0, 0))
    shadow.putalpha(resized.getchannel("A").point(lambda a: a * 90 // 255))
    canvas.paste(shadow, (x + 3, y + 4), shadow)
    canvas.paste(resized, (x, y), resized)
    return w

def _draw_badge(draw, right_x, y, text, accent) -> None:
    font = _font(36, "Bold")
    w, h = int(_text_width(draw, text, font)) + 64, 72
    draw.rounded_rectangle([right_x - w, y, right_x, y + h], radius=h // 2, fill=accent)
    _draw_rtl(draw, (right_x - w // 2, y + h // 2 + 2), text, font, PAPER, anchor="mm")


def _draw_counter(draw, index, total) -> None:
    font = _font(32, "Bold")
    text = f"{index} / {total}"
    w, x, y, h = int(draw.textlength(text, font=font)) + 44, 48, SLIDE_H - 108, 60
    draw.rounded_rectangle([x, y, x + w, y + h], radius=h // 2, fill=(0, 0, 0, 150))
    draw.text((x + w // 2, y + h // 2), text, font=font, fill=PAPER, anchor="mm")


def _designed_background(img, accent) -> Image.Image:
    if img is not None:
        bg = _cover_crop(img, SLIDE_W, SLIDE_H).filter(ImageFilter.GaussianBlur(42))
        return ImageEnhance.Brightness(bg).enhance(0.42)
    bg = Image.new("RGB", (SLIDE_W, SLIDE_H), INK)
    draw = ImageDraw.Draw(bg, "RGBA")
    for i in range(14):
        r = 180 + i * 70
        draw.ellipse([SLIDE_W - r, -r // 2, SLIDE_W + r, r],
                     fill=accent + (max(6, 42 - i * 3),))
    return bg


def _render_cover(slide, img, index, total) -> Image.Image:
    accent = _hex_to_rgb(slide["accent"])
    canvas = _enhance(_cover_crop(img, SLIDE_W, SLIDE_H)) if img is not None \
        else _designed_background(None, accent)
    canvas = _gradient_overlay(canvas)
    _paste_logo_chip(canvas, 48, 48, height=96)
    draw = ImageDraw.Draw(canvas, "RGBA")
    _draw_badge(draw, SLIDE_W - 48, 60, slide["badge"], accent)

    margin, max_w = 64, SLIDE_W - 128
    for size in (72, 66, 60, 54, 48):
        font = _font(size, "ExtraBold")
        lines = _wrap(draw, slide["title"], font, max_w, max_lines=4)
        fits = all(_text_width(draw, ln, font) <= max_w for ln in lines)
        if (len(lines) <= 3 and fits) or size == 48:
            break
    line_h = int(size * 1.32)
    meta = slide.get("meta", "")
    block_h = line_h * len(lines) + (64 if meta else 0)
    y = SLIDE_H - 150 - block_h
    draw.rounded_rectangle([SLIDE_W - margin - 10, y + 6, SLIDE_W - margin,
                            y + block_h - 6], radius=5, fill=accent)
    for line in lines:
        _draw_rtl(draw, (SLIDE_W - margin - 36, y), line, font, PAPER,
                  anchor="ra", stroke_width=2, stroke_fill=(0, 0, 0, 160))
        y += line_h
    if meta:
        _draw_rtl(draw, (SLIDE_W - margin - 36, y + 8), meta,
                  _font(36, "Bold"), MUTED, anchor="ra")
    _draw_counter(draw, index, total)
    return canvas


def _render_full(slide, img, index, total) -> Image.Image:
    """The complete image, as it is, whatever its dimensions — clean.

    The artwork is scaled to the largest size that fits the whole
    1080x1350 slide without cropping: a portrait poster fills the
    slide almost edge to edge, a landscape visual fills the width.
    Nothing is drawn over the picture itself: no badge, no logo, no
    counter. When a landscape visual leaves blurred space above and
    below, the logo/badge/counter sit in that leftover space only.
    """
    accent = _hex_to_rgb(slide["accent"])
    canvas = _designed_background(img, accent)
    if img is None:
        _paste_logo_chip(canvas, 48, 44, height=88)
        draw = ImageDraw.Draw(canvas, "RGBA")
        _draw_badge(draw, SLIDE_W - 48, 52, slide["badge"], accent)
        _draw_counter(draw, index, total)
        return canvas
    fitted = ImageOps.contain(img, (SLIDE_W, SLIDE_H),  # artwork as-is
                              Image.LANCZOS)
    x = (SLIDE_W - fitted.width) // 2
    y = (SLIDE_H - fitted.height) // 2
    canvas.paste(fitted, (x, y))
    # Overlays only where blurred backdrop remains clear of the art.
    if y >= 150:  # enough headroom above a landscape visual
        _paste_logo_chip(canvas, 48, 36, height=84)
        draw = ImageDraw.Draw(canvas, "RGBA")
        _draw_badge(draw, SLIDE_W - 48, 44, slide["badge"], accent)
    if SLIDE_H - (y + fitted.height) >= 130:
        _draw_counter(ImageDraw.Draw(canvas, "RGBA"), index, total)
    return canvas

def _render_details(slide, img, index, total) -> Image.Image:
    accent = _hex_to_rgb(slide["accent"])
    canvas = _gradient_overlay(_designed_background(img, accent),
                               top_alpha=120, bottom_alpha=215, start=0.05)
    _paste_logo_chip(canvas, 48, 44, height=88)
    draw = ImageDraw.Draw(canvas, "RGBA")
    _draw_badge(draw, SLIDE_W - 48, 52, slide["badge"], accent)

    margin, max_w, y = 72, SLIDE_W - 188, 240
    for tsize in (56, 50, 44, 38):
        title_font = _font(tsize, "ExtraBold")
        title_lines = _wrap(draw, slide["title"], title_font, max_w,
                            max_lines=3)
        if all(_text_width(draw, ln, title_font) <= max_w
               for ln in title_lines) or tsize == 38:
            break
    for line in title_lines:
        _draw_rtl(draw, (SLIDE_W - margin, y), line, title_font, PAPER, anchor="ra")
        y += int(tsize * 1.36)
    y += 28
    draw.rounded_rectangle([SLIDE_W - margin - 150, y, SLIDE_W - margin, y + 10],
                           radius=5, fill=accent)
    y += 64
    details = slide.get("details") or ([slide["meta"]] if slide.get("meta") else [])
    body_font = _font(42, "Bold")
    for detail in details[:5]:
        draw.ellipse([SLIDE_W - margin - 22, y + 15, SLIDE_W - margin, y + 37],
                     fill=accent)
        for line in _wrap(draw, detail, body_font, max_w - 30, max_lines=3):
            _draw_rtl(draw, (SLIDE_W - margin - 48, y), line, body_font, PAPER,
                      anchor="ra")
            y += 60
        y += 34
        if y > SLIDE_H - 220:
            break
    _draw_counter(draw, index, total)
    return canvas


_RENDERERS = {"cover": _render_cover, "full": _render_full, "details": _render_details}


def export_slides(news: dict[str, Any],
                  out_dir: Path | None = None) -> tuple[list[Path], str]:
    """Render the carousel as high-quality 1080x1350 JPEGs (always >= 2)."""
    target_dir = Path(out_dir) if out_dir else OUT_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    slides, mode = build_carousel_payload(news)
    # exact=True: the stored URL is the variant vision accepted;
    # never silently swap in an unvetted upgraded variant.
    img = load_image(slides[0].get("image"), exact=True)
    if slides[0].get("image") and img is None:
        logger.warning("Slide image could not be loaded; using designed background.")
        for slide in slides:
            if slide["kind"] == "full":
                # Never an empty "full image" slide: show details.
                slide["kind"] = "details"
                slide["badge"] = "أهم التفاصيل"
                if not slide.get("details"):
                    slide["details"] = [slide["title"]]
    exported: list[Path] = []
    for slide in slides:
        canvas = _RENDERERS[slide["kind"]](slide, img, int(slide["index"]), len(slides))
        out_path = target_dir / f"{int(slide['index']):02d}_{slide['kind']}.jpg"
        canvas.save(out_path, "JPEG", quality=JPEG_QUALITY, subsampling=0,
                    optimize=True, progressive=False)
        if out_path.stat().st_size > 8 * 1024 * 1024:
            canvas.save(out_path, "JPEG", quality=82, optimize=True)
        exported.append(out_path)
    if len(exported) < 2:
        raise RuntimeError("فشل تصدير الكاروسيل: المطلوب صورتان على الأقل.")
    return exported, mode


def export_slides_png(news: dict[str, Any], out_dir: Path | None = None,
                      preview_path: Path | None = None) -> tuple[list[Path], str]:
    """Backward-compatible alias. Output is JPEG now (Instagram requirement)."""
    return export_slides(news, out_dir=out_dir)
