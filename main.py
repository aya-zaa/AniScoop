import os
import json
import time
import html
import asyncio
import base64
import logging
from pathlib import Path
from datetime import datetime
import feedparser
import requests
from bs4 import BeautifulSoup
from telegram import Bot, InputMediaPhoto
from dotenv import load_dotenv
from groq import Groq
from openai import OpenAI
from typing import Any
from media_builder import (
    BASE_DIR,
    export_slides_png,
    is_high_priority_news,
    is_valid_image,
)

# Configure structured logging for CLI and GitHub Actions output.
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("AniScoop")

# Load environment variables from .env when present.
load_dotenv()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID")
GROQ_API_KEY = (os.getenv("GROQ_API_KEY") or "").strip()
OPENROUTER_API_KEY = (os.getenv("OPENROUTER_API_KEY") or "").strip()

# Optional Instagram Graph API credentials.
IG_USER_ID = os.getenv("IG_USER_ID")
IG_ACCESS_TOKEN = os.getenv("IG_ACCESS_TOKEN")
IG_API_VERSION = os.getenv("IG_API_VERSION", "v27.0")
# Optional public base URL if you host exported PNGs (e.g. https://raw.githubusercontent.com/<user>/<repo>/<branch>)
PUBLIC_MEDIA_BASE_URL = os.getenv("PUBLIC_MEDIA_BASE_URL", "").rstrip("/")

HISTORY_FILE = "anime_history.json"
QUEUE_FILE = "anime_queue.json"
SLIDES_WORK_DIR = BASE_DIR / "out_slides"

ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")

# Scheduling and retry constants.
CHECK_INTERVAL_SECONDS = 600
NORMAL_GAP_SECONDS = 0       # كان 5400 (بدّله مؤقتاً لـ 0 أو 60 للتجربة)
URGENT_GAP_SECONDS = 0       # اختياري: كان 180
MAX_ADMIN_DRAFTS_PER_DAY = 2
MAX_RETRIES = 3
FEED_SCAN_LIMIT = 10
MIN_HYPE_SCORE = int(os.getenv("MIN_HYPE_SCORE", "4"))

client = Groq(api_key=GROQ_API_KEY) if GROQ_API_KEY else None
openrouter_client = (
    OpenAI(
        base_url="https://openrouter.ai/api/v1",
        api_key=OPENROUTER_API_KEY,
        default_headers={
            "HTTP-Referer": "https://github.com/aya-zaa/AniScoop",
            "X-Title": "AniScoop",
        },
    )
    if OPENROUTER_API_KEY
    else None
)

# Ordered LLM fallback chain for news analysis and Arabic copywriting.
TEXT_MODELS = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
]
OPENROUTER_TEXT_MODELS = [
    m.strip()
    for m in (
        os.getenv(
            "OPENROUTER_TEXT_MODELS",
            "openrouter/free,meta-llama/llama-3.3-70b-instruct:free,qwen/qwen3-next-80b-a3b-instruct:free",
        )
    ).split(",")
    if m.strip()
]

VISION_MODEL = "qwen/qwen3.8-27b"
OPENROUTER_VISION_MODELS = [
    m.strip()
    for m in (
        os.getenv(
            "OPENROUTER_VISION_MODELS",
            "google/gemma-4-31b-it:free,nvidia/nemotron-3.5-super-vl:free,openrouter/free",
        )
    ).split(",")
    if m.strip()
]

# RSS sources for anime news ingestion.
RSS_FEEDS = [
    "https://www.animenewsnetwork.com/all/rss.xml",
    "https://cr-news-api-service.prd.crunchyrollsvc.com/v1/en-US/rss",
]


# ---------- JSON Helpers ----------
def load_json(path, default):
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"Failed to load {path}: {e}")
        return default


def save_json(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_history():
    return load_json(HISTORY_FILE, [])


def save_history(history):
    save_json(HISTORY_FILE, history[-200:])


def load_queue():
    return load_json(QUEUE_FILE, [])


def save_queue(queue):
    save_json(QUEUE_FILE, queue)


def _extract_json_object(raw):
    start = raw.find("{")
    end = raw.rfind("}") + 1
    if start < 0 or end <= start:
        raise ValueError("No JSON object found in model output")
    return json.loads(raw[start:end])


def _is_rate_limit_error(err: Exception) -> bool:
    txt = str(err).lower()
    return "429" in txt or "rate_limit" in txt or "tokens per day" in txt or "tpd" in txt


def _chat_completion_with_fallback(
    messages: list[dict[str, Any]],
    *,
    groq_models: list[str],
    openrouter_models: list[str],
    max_tokens: int,
    role_label: str,
):
    last_error = None
    saw_rate_limit = False

    if client:
        for model_name in groq_models:
            try:
                logger.info(f"[{role_label}] Trying Groq model: {model_name}")
                resp = client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    max_tokens=max_tokens,
                )
                content = (resp.choices[0].message.content or "").strip()
                if content:
                    return content
                raise ValueError("Empty response content from Groq")
            except Exception as e:
                last_error = e
                if _is_rate_limit_error(e):
                    saw_rate_limit = True
                logger.warning(f"[{role_label}] Groq model {model_name} failed, switching... ({e})")

    if openrouter_client:
        for model_name in openrouter_models:
            try:
                logger.info(f"[{role_label}] Trying OpenRouter fallback model: {model_name}")
                resp = openrouter_client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    max_tokens=max_tokens,
                )
                content = (resp.choices[0].message.content or "").strip()
                if content:
                    return content
                raise ValueError("Empty response content from OpenRouter")
            except Exception as e:
                last_error = e
                if _is_rate_limit_error(e):
                    saw_rate_limit = True
                logger.warning(f"[{role_label}] OpenRouter model {model_name} failed, switching... ({e})")

    if saw_rate_limit:
        raise RuntimeError(f"RATE_LIMIT_429: {last_error}")
    raise RuntimeError(f"[{role_label}] All providers/models failed. Last error: {last_error}")


# ---------- Image Extraction & Safety Check ----------
def extract_image_url(entry):
    if "media_content" in entry and entry.media_content:
        return entry.media_content[0].get("url")
    if "media_thumbnail" in entry and entry.media_thumbnail:
        return entry.media_thumbnail[0].get("url")
    summary_html = entry.get("summary", "") or entry.get("description", "")
    if "<img" in summary_html:
        soup = BeautifulSoup(summary_html, "html.parser")
        img = soup.find("img")
        if img and img.get("src"):
            return img["src"]
    link = entry.get("link", "")
    if link:
        try:
            r = requests.get(link, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
            soup = BeautifulSoup(r.text, "html.parser")
            og_img = soup.find("meta", property="og:image")
            if og_img and og_img.get("content"):
                return og_img["content"]
        except Exception:
            pass
    return None


def _clean_anime_query(title_en):
    """Strip common release/marketing tokens to improve Jikan search recall."""
    stop_words = {
        "season", "part", "cour", "anime", "announced", "announces",
        "trailer", "pv", "teaser", "visual", "key", "episode", "episodes",
        "film", "movie", "ova", "oad", "2025", "2026", "2027", "2028",
    }
    tokens = []
    for raw in title_en.replace(":", " ").replace("-", " ").split():
        low = raw.lower().strip("()[]\"',.")
        if low and low not in stop_words and not low.isdigit():
            tokens.append(raw.strip("()[]\"',."))
    return " ".join(tokens[:4]) if tokens else " ".join(title_en.split()[:3])


def find_safe_image_candidates(entry, title_en):
    """Collect candidate images from RSS, article HTML, and Jikan API."""
    candidates = []

    primary = extract_image_url(entry)
    if primary:
        candidates.append(primary)

    link = entry.get("link", "")
    if link:
        try:
            r = requests.get(link, timeout=8, headers={"User-Agent": "Mozilla/5.0"})
            soup = BeautifulSoup(r.text, "html.parser")
            for img in soup.find_all("img"):
                src = img.get("src") or img.get("data-src") or ""
                if src.startswith("http") and src not in candidates:
                    lower = src.lower()
                    if any(skip in lower for skip in ["logo", "icon", "avatar", "banner-ad", "pixel", "svg"]):
                        continue
                    candidates.append(src)
                    if len(candidates) >= 5:
                        break
        except Exception:
            pass

    try:
        clean_title = _clean_anime_query(title_en)
        jikan_url = "https://api.jikan.moe/v4/anime"
        jr = requests.get(jikan_url, params={"q": clean_title, "limit": 4}, timeout=8).json()
        for anime in jr.get("data", []):
            imgs = anime.get("images", {})
            for fmt in ("jpg", "webp"):
                for size_key in ("large_image_url", "image_url"):
                    img_url = imgs.get(fmt, {}).get(size_key)
                    if img_url and img_url not in candidates:
                        candidates.append(img_url)
    except Exception:
        pass

    return candidates


def get_best_safe_image(entry, title_en, max_search_rounds=3):
    """Iteratively search and validate candidate images until one passes safety checks."""
    queries = [
        title_en,
        _clean_anime_query(title_en),
        " ".join(title_en.split()[:2]),
    ]
    seen_urls = set()

    for round_num in range(1, max_search_rounds + 1):
        query = queries[(round_num - 1) % len(queries)]
        candidates = find_safe_image_candidates(entry, query)

        for idx, url in enumerate(candidates, 1):
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)
            logger.info(f"[Round {round_num}] Checking image candidate {idx}/{len(candidates)}: {url}")
            safe, _ = check_image_safety(url)
            if safe:
                return url

        if round_num < max_search_rounds:
            time.sleep(1.5)

    logger.warning(f"No safe image found after {max_search_rounds} rounds for: {title_en}")
    return None


def fetch_full_article_text(link):
    try:
        r = requests.get(link, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
        soup = BeautifulSoup(r.text, "html.parser")
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        full_text = "\n".join(p for p in paragraphs if len(p) > 40)
        return full_text[:3000]
    except Exception:
        return ""


def check_image_safety(image_url) -> tuple[bool, bool]:
    """Returns (is_safe, provider_quota_or_network_error)."""
    if not image_url:
        return False, False
    try:
        img_resp = requests.get(
            image_url,
            timeout=10,
            headers={"User-Agent": "Mozilla/5.0"},
        )
        img_resp.raise_for_status()
        content_type = img_resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
        img_b64 = base64.b64encode(img_resp.content).decode("utf-8")
        data_url = f"data:{content_type};base64,{img_b64}"

        messages = [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": (
                            "Inspect this anime image strictly for a family-friendly audience. "
                            "Reply with ONLY a JSON object: {\"safe\": true} or {\"safe\": false}. "
                            "Set safe to false if the image contains any nudity, revealing outfits, "
                            "suggestive poses, ecchi, fanservice, sexually suggestive themes, or explicit content."
                        ),
                    },
                    {
                        "type": "image_url",
                        "image_url": {"url": data_url},
                    },
                ],
            }
        ]
        raw_content = _chat_completion_with_fallback(
            messages,
            groq_models=[VISION_MODEL],
            openrouter_models=OPENROUTER_VISION_MODELS,
            max_tokens=150,
            role_label="vision",
        )
        result = _extract_json_object(raw_content)
        is_safe = bool(result.get("safe", False))
        if not is_safe:
            logger.info("Image rejected by safety filter (suggestive/NSFW detected).")
        return is_safe, False
    except Exception as e:
        quota_err = _is_rate_limit_error(e)
        logger.warning(f"Image safety check failed: {e}")
        return False, quota_err


def is_image_safe(image_url):
    safe, _ = check_image_safety(image_url)
    return safe


# ---------- AI News Analysis & Arabic Post Generation ----------
def analyze_and_write_post(title, summary, recent_history):
    recent_titles = "\n".join(
        [f"- [{h.get('status', '')}] {h.get('title_en', h.get('title_ar', ''))}" for h in recent_history[-25:]]
    )

    prompt = f"""
You are a professional anime news editor for an Arabic Telegram and Instagram channel called AniScoop.
Analyze the English news article below, compare it against recently published news, rate its mainstream popularity, and return ONLY a valid JSON object matching this exact schema:

{{
  "should_publish": true or false,
  "is_update": true or false,
  "is_urgent": true or false,
  "hype_score": 1 to 10 integer,
  "status": "رسمي" or "إشاعة / غير رسمي" or "تأكيد / تحديث",
  "title_ar": "Catchy, concise Arabic title. Keep official anime names clean.",
  "post_text": "Well-formatted Arabic post (60 to 110 words) modeled after top anime news pages: 1 short hook sentence, then 2 to 4 crisp bullet points with '• ' for confirmed facts (release date, studio, cast, song, platform), separated by blank lines (\\n\\n), ending with 1 short Arabic engagement question. No URLs."
}}

STRICT RULES:
1. NEVER write placeholders like "(اسم الفرقة إذا متوفر)", "[insert]", "TBD", or mention missing info. If a detail is NOT in the provided text, OMIT it completely.
2. Only state facts directly present in the article text below. Do NOT invent dates, studios, cast members, or events.
3. Set should_publish = false for: ads, merchandise promos, minor reviews, duplicates with NO new facts, or purely local/regional TV broadcast/dub promos (like French/European local airtimes) unless it is a huge global event.
4. If the article mentions an anime from the recent list WITH new info: set should_publish = true, is_update = true, and status = "تأكيد / تحديث".
5. Set "is_urgent" to true ONLY for major breaking news (major season/film announcement, sudden delay/cancellation, blockbuster trailer/release date). Otherwise false.
6. hype_score (integer 1 to 10):
   - 9 to 10: massive global franchises/sequels/movies (top mainstream hits, major Jump Festa announcements)
   - 6 to 8: popular seasonal anime, notable manga adaptations, major studios
   - 4 to 5: standard seasonal anime news worth sharing
   - 1 to 3: obscure/minor updates, very small cast/merch notices, or regional-only promos
7. If it is a leak/unconfirmed rumor: set status = "إشاعة / غير رسمي". If official: set status = "رسمي".
8. ALWAYS write "title_ar" and "post_text" in Arabic.

Recently published news:
{recent_titles if recent_titles else "No previous news yet."}

New article (English):
Title: {title}
Content: {summary}
"""

    raw_content = _chat_completion_with_fallback(
        [{"role": "user", "content": prompt}],
        groq_models=TEXT_MODELS,
        openrouter_models=OPENROUTER_TEXT_MODELS,
        max_tokens=2000,
        role_label="text",
    )
    return _extract_json_object(raw_content)


# ---------- Slide Builder Bridge ----------
def _infer_news_type(item: dict) -> str:
    if item.get("is_urgent"):
        return "breaking"
    status = str(item.get("status", ""))
    title = f"{item.get('title_ar', '')} {item.get('title_en', '')}".lower()
    if "إشاعة" in status or "غير رسمي" in status:
        return "rumor"
    if "تأجيل" in title or "delay" in title or "postpone" in title:
        return "delay"
    if "cast" in title or "staff" in title or "طاقم" in title:
        return "cast"
    if "episode" in title or "حلقة" in title:
        return "episode"
    return "poster"


def _build_news_payload_for_slides(item: dict) -> dict:
    news_type = _infer_news_type(item)
    payload = {
        "type": news_type,
        "title": item.get("title_ar") or item.get("title_en") or "خبر أنمي",
        "meta": item.get("status", "رسمي"),
        "image": item.get("image_url"),
        "is_breaking": bool(item.get("is_urgent", False)),
        "is_popular": is_high_priority_news(item),
        "extra_slides": item.get("extra_slides") or [],
    }
    return payload


def _slide_to_public_url(slide_path: Path) -> str | None:
    if not PUBLIC_MEDIA_BASE_URL:
        return None
    rel = slide_path.relative_to(BASE_DIR).as_posix()
    return f"{PUBLIC_MEDIA_BASE_URL}/{rel}"


def _wait_ig_container_ready(creation_id: str, timeout_s: int = 30):
    status_url = f"https://graph.facebook.com/{IG_API_VERSION}/{creation_id}"
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            r = requests.get(
                status_url,
                params={"fields": "status_code", "access_token": IG_ACCESS_TOKEN},
                timeout=15,
            ).json()
            code = r.get("status_code")
            if code == "FINISHED":
                return True
            if code == "ERROR":
                logger.warning(f"IG container {creation_id} entered ERROR state: {r}")
                return False
        except Exception:
            pass
        time.sleep(2)
    return True


def _format_ig_error(payload: Any) -> str:
    if isinstance(payload, dict):
        err = payload.get("error") if isinstance(payload.get("error"), dict) else payload
        msg = err.get("message") or str(payload)
        code = err.get("code")
        subcode = err.get("error_subcode")
        trace = err.get("fbtrace_id")
        parts = [f"message={msg}"]
        if code is not None:
            parts.append(f"code={code}")
        if subcode is not None:
            parts.append(f"subcode={subcode}")
        if trace:
            parts.append(f"fbtrace_id={trace}")
        return " | ".join(parts)
    return str(payload)


def _is_ig_access_blocked(reason: str) -> bool:
    low = reason.lower()
    return "api access blocked" in low or "5258005" in low


async def _notify_admin_ig_error(bot: Bot, title_ar: str, reason: str):
    if not ADMIN_CHAT_ID:
        return
    msg = (
        "⚠️ تنبيه إنستغرام (AniScoop)\n\n"
        f"الخبر: {title_ar}\n"
        f"السبب: {reason}\n"
        "ملاحظة: تم النشر على تيليغرام، وإذا كان السبب حظر وصول API من Meta فلا يفيد تكرار المحاولة في نفس الدورة."
    )
    try:
        await bot.send_message(chat_id=ADMIN_CHAT_ID, text=msg)
    except Exception as e:
        logger.warning(f"Failed to send IG error alert to admin: {e}")


# ---------- Instagram Publisher (Single & Carousel) ----------
def publish_to_instagram_slides(slide_paths: list[Path], fallback_image_url: str | None, caption: str, max_attempts=2):
    if not (IG_USER_ID and IG_ACCESS_TOKEN):
        return False, "IG_USER_ID or IG_ACCESS_TOKEN missing", False

    urls: list[str] = []
    for p in slide_paths:
        pub_url = _slide_to_public_url(p)
        if pub_url:
            urls.append(pub_url)

    if not urls and fallback_image_url and is_valid_image(fallback_image_url):
        urls = [fallback_image_url]

    if not urls:
        reason = "no public URLs available for exported PNG slides (set PUBLIC_MEDIA_BASE_URL)"
        logger.warning(f"Instagram skipped: {reason}.")
        return False, reason, False

    last_reason = "unknown error"
    blocked = False

    for attempt in range(1, max_attempts + 1):
        try:
            create_url = f"https://graph.facebook.com/{IG_API_VERSION}/{IG_USER_ID}/media"

            if len(urls) == 1:
                r1 = requests.post(
                    create_url,
                    data={
                        "image_url": urls[0],
                        "caption": caption,
                        "access_token": IG_ACCESS_TOKEN,
                    },
                    timeout=30,
                ).json()
                creation_id = r1.get("id")
                if not creation_id:
                    last_reason = _format_ig_error(r1)
                    blocked = _is_ig_access_blocked(last_reason)
                    logger.warning(f"Instagram single container failed (attempt {attempt}/{max_attempts}): {last_reason}")
                    if blocked:
                        break
                    continue
                _wait_ig_container_ready(creation_id)
            else:
                children_ids = []
                for img_url in urls[:10]:
                    rc = requests.post(
                        create_url,
                        data={
                            "image_url": img_url,
                            "is_carousel_item": "true",
                            "access_token": IG_ACCESS_TOKEN,
                        },
                        timeout=30,
                    ).json()
                    cid = rc.get("id")
                    if not cid:
                        last_reason = _format_ig_error(rc)
                        blocked = _is_ig_access_blocked(last_reason)
                        logger.warning(f"Instagram carousel child failed: {last_reason}")
                        children_ids = []
                        break
                    _wait_ig_container_ready(cid)
                    children_ids.append(cid)

                if blocked:
                    break

                if len(children_ids) < 2:
                    last_reason = f"carousel children incomplete ({last_reason})"
                    logger.warning(f"Instagram carousel children incomplete (attempt {attempt}/{max_attempts})")
                    continue

                r1 = requests.post(
                    create_url,
                    data={
                        "media_type": "CAROUSEL",
                        "children": ",".join(children_ids),
                        "caption": caption,
                        "access_token": IG_ACCESS_TOKEN,
                    },
                    timeout=30,
                ).json()
                creation_id = r1.get("id")
                if not creation_id:
                    last_reason = _format_ig_error(r1)
                    blocked = _is_ig_access_blocked(last_reason)
                    logger.warning(f"Instagram carousel container failed (attempt {attempt}/{max_attempts}): {last_reason}")
                    if blocked:
                        break
                    continue
                _wait_ig_container_ready(creation_id)

            publish_url = f"https://graph.facebook.com/{IG_API_VERSION}/{IG_USER_ID}/media_publish"
            r2 = requests.post(
                publish_url,
                data={"creation_id": creation_id, "access_token": IG_ACCESS_TOKEN},
                timeout=30,
            ).json()
            if "id" in r2:
                logger.info(f"Published to Instagram ({len(urls)} slide(s))! ID: {r2['id']}")
                return True, "", False
            last_reason = _format_ig_error(r2)
            blocked = _is_ig_access_blocked(last_reason)
            logger.warning(f"Instagram publish failed (attempt {attempt}/{max_attempts}): {last_reason}")
            if blocked:
                break
        except Exception as e:
            last_reason = str(e)
            logger.warning(f"Instagram error (attempt {attempt}/{max_attempts}): {e}")
        time.sleep(2)

    return False, last_reason, blocked


# ---------- Step 1: Collect & Queue New News (Oldest -> Newest) ----------
def collect_news_to_queue():
    history = load_history()
    queue = load_queue()

    known_links = {item["link"] for item in history} | {item["link"] for item in queue}
    added_count = 0

    for url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            for entry in reversed(feed.entries[:FEED_SCAN_LIMIT]):
                link = entry.get("link", "")
                if not link or link in known_links:
                    continue

                title = entry.get("title", "")
                raw_summary = entry.get("summary", "")
                short_summary = BeautifulSoup(raw_summary, "html.parser").get_text()[:600]
                full_text = fetch_full_article_text(link)
                article_content = full_text if len(full_text) > len(short_summary) else short_summary

                if len(article_content.strip()) < 60:
                    logger.info(f"Skipped (insufficient source text): {title[:50]}")
                    continue

                logger.info(f"Analyzing for queue: {title[:50]}...")
                try:
                    ai_data = analyze_and_write_post(title, article_content, history)
                except Exception as e:
                    if _is_rate_limit_error(e):
                        logger.warning(f"Rate limit reached during analysis; stopping feed scan for this cycle: {e}")
                        return
                    raise

                if not ai_data.get("should_publish", False):
                    logger.info("Skipped (duplicate or irrelevant)")
                    history.append({"link": link, "title_en": title, "status": "تخطي"})
                    known_links.add(link)
                    save_history(history)
                    continue

                is_urgent = bool(ai_data.get("is_urgent", False))
                try:
                    hype_score = max(1, min(10, int(ai_data.get("hype_score", 5))))
                except (TypeError, ValueError):
                    hype_score = 5

                if hype_score < MIN_HYPE_SCORE and not is_urgent:
                    logger.info(f"Skipped (low hype={hype_score}): {title[:60]}")
                    history.append({
                        "link": link,
                        "title_en": title,
                        "status": f"تخطي - أولوية منخفضة ({hype_score})",
                    })
                    known_links.add(link)
                    save_history(history)
                    continue

                title_ar = ai_data.get("title_ar", title)
                status_tag = ai_data.get("status", "رسمي")
                post_body = ai_data.get("post_text", "")
                icon = "🚨" if is_urgent or "تحديث" in status_tag or "تأكيد" in status_tag else ("👀" if "إشاعة" in status_tag else "🔥")

                safe_image_url = get_best_safe_image(entry, title, max_search_rounds=3)
                allow_solo_cover = is_high_priority_news({
                    "title_en": title,
                    "title_ar": title_ar,
                    "status": status_tag,
                    "is_urgent": is_urgent,
                    "hype_score": hype_score,
                })

                if not safe_image_url and not allow_solo_cover:
                    logger.warning(f"Not queuing (no safe image & not high priority): {title[:60]}")
                    history.append({
                        "link": link,
                        "title_en": title,
                        "status": "تخطي - بلا صورة",
                    })
                    known_links.add(link)
                    save_history(history)
                    continue

                if not safe_image_url and allow_solo_cover:
                    logger.warning(f"Queuing as SOLO COVER exception (no raw image, urgent/popular): {title_ar}")

                queue.append({
                    "link": link,
                    "title_en": title,
                    "title_ar": title_ar,
                    "status": status_tag,
                    "icon": icon,
                    "post_body": post_body,
                    "image_url": safe_image_url,
                    "image_verified": bool(safe_image_url),
                    "is_urgent": is_urgent,
                    "hype_score": hype_score,
                    "queue_state": "pending",
                    "retries": 0,
                    "ig_retries": 0,
                    "tg_published": False,
                    "tg_published_at": None,
                    "source_excerpt": article_content[:400],
                    "queued_at": datetime.now().isoformat(),
                })
                known_links.add(link)
                added_count += 1
                save_queue(queue)
                logger.info(
                    f"Added to queue ({len(queue)} waiting, urgent={is_urgent}, hype={hype_score}, "
                    f"has_img={bool(safe_image_url)}): {title_ar}"
                )

        except Exception as e:
            logger.error(f"Feed error ({url}): {e}")

    if added_count:
        logger.info(f"Total newly queued: {added_count}")


# ---------- Step 2: Publish Next Due Item from Queue ----------
def _finalize_item(queue, history, item, ig_published, published_at, mode="carousel", ig_error=""):
    if item in queue:
        queue.remove(item)
    history.append({
        "link": item["link"],
        "title_en": item["title_en"],
        "title_ar": item["title_ar"],
        "status": item["status"],
        "is_urgent": item.get("is_urgent", False),
        "hype_score": item.get("hype_score", 5),
        "media_mode": mode,
        "tg_published": True,
        "ig_published": bool(ig_published),
        "ig_error": ig_error,
        "published_at": published_at,
    })
    save_queue(queue)
    save_history(history)


async def _send_telegram_slides(bot: Bot, chat_id: str, slide_paths: list[Path], caption_html: str, caption_plain: str):
    if len(slide_paths) == 1:
        p = slide_paths[0]
        with open(p, "rb") as fh:
            if len(caption_html) <= 1024:
                await bot.send_photo(chat_id=chat_id, photo=fh, caption=caption_html, parse_mode="HTML")
            else:
                await bot.send_photo(chat_id=chat_id, photo=fh)
                await bot.send_message(chat_id=chat_id, text=caption_html, parse_mode="HTML")
        return

    media_group = []
    handles = []
    try:
        for idx, p in enumerate(slide_paths[:10]):
            fh = open(p, "rb")
            handles.append(fh)
            if idx == 0 and len(caption_plain) <= 1024:
                media_group.append(InputMediaPhoto(media=fh, caption=caption_plain))
            else:
                media_group.append(InputMediaPhoto(media=fh))
        await bot.send_media_group(chat_id=chat_id, media=media_group)
        if len(caption_html) > 1024:
            await bot.send_message(chat_id=chat_id, text=caption_html, parse_mode="HTML")
    finally:
        for fh in handles:
            fh.close()


async def process_queue():
    queue = load_queue()
    if not queue:
        return

    history = load_history()

    # Drop legacy queued items that have no image and are neither urgent nor popular.
    cleaned_queue = []
    dropped_no_img = 0
    for item in queue:
        if (
            item.get("queue_state", "pending") == "pending"
            and not item.get("tg_published")
            and not item.get("image_url")
            and not is_high_priority_news(item)
        ):
            dropped_no_img += 1
            history.append({
                "link": item.get("link", ""),
                "title_en": item.get("title_en", ""),
                "title_ar": item.get("title_ar", ""),
                "status": "تجاهل - بلا صورة محفوظة",
            })
            logger.warning(f"Ignored queued item without image: {item.get('title_ar', item.get('link'))}")
        else:
            cleaned_queue.append(item)

    if dropped_no_img:
        queue = cleaned_queue
        save_queue(queue)
        save_history(history)

    now = datetime.now()
    bot = Bot(token=TELEGRAM_BOT_TOKEN)

    # First: retry Instagram ONLY for items already published to Telegram.
    ig_pending = [
        item for item in queue
        if item.get("queue_state", "pending") == "pending" and item.get("tg_published")
    ]
    for item in ig_pending:
        if item not in queue:
            continue
        pub_ts = item.get("tg_published_at") or now.isoformat()
        if not (IG_USER_ID and IG_ACCESS_TOKEN):
            logger.warning("IG_USER_ID or IG_ACCESS_TOKEN missing; finalizing item as Telegram-only.")
            _finalize_item(queue, history, item, False, pub_ts, mode=item.get("media_mode", "carousel"), ig_error="missing credentials")
            continue

        ig_caption = (
            f"{item['icon']} [{item['status']}] {item['title_ar']}\n\n"
            f"{item['post_body']}\n\n"
            f"#أنمي #أخبار_الأنمي #AniScoop #AnimeNews"
        )
        saved_slides = [Path(p) for p in item.get("exported_slides", []) if Path(p).is_file()]
        ig_ok, ig_err, blocked = publish_to_instagram_slides(saved_slides, item.get("image_url"), ig_caption)
        if ig_ok:
            _finalize_item(queue, history, item, True, pub_ts, mode=item.get("media_mode", "carousel"))
            logger.info(f"Instagram retry succeeded: {item['title_ar']}")
        else:
            await _notify_admin_ig_error(bot, item["title_ar"], ig_err)
            item["ig_retries"] = item.get("ig_retries", 0) + 1
            item["last_ig_error"] = ig_err
            if blocked or item["ig_retries"] >= MAX_RETRIES:
                _finalize_item(queue, history, item, False, pub_ts, mode=item.get("media_mode", "carousel"), ig_error=ig_err)
                logger.warning(f"Instagram finalized as failed ({ig_err}): {item['title_ar']}")
            else:
                save_queue(queue)
                logger.warning(f"Instagram retry failed ({item['ig_retries']}/{MAX_RETRIES}): {item['title_ar']}")

    pending_indices = [
        i for i, item in enumerate(queue)
        if item.get("queue_state", "pending") == "pending"
        and not item.get("tg_published")
        and (item.get("image_url") or is_high_priority_news(item))
    ]
    if not pending_indices:
        logger.info("No pending items eligible in queue.")
        return

    today_str = now.date().isoformat()
    admin_drafts_today = sum(
        1 for h in history
        if h.get("status") == "أُرسل للأدمن"
        and h.get("sent_to_admin_at", "").startswith(today_str)
    )

    ordered_indices = sorted(
        pending_indices,
        key=lambda i: (
            0 if queue[i].get("is_urgent", False) else 1,
            -int(queue[i].get("hype_score", 5) or 5),
            i,
        ),
    )

    pub_times = []
    skip_statuses = ("تخطي", "تخطي - بلا صورة", "تجاهل - بلا صورة محفوظة", "أُرسل للأدمن")
    for h in history:
        st = h.get("status", "")
        if st not in skip_statuses and not st.startswith("تخطي -") and h.get("published_at"):
            try:
                pub_times.append(datetime.fromisoformat(h["published_at"]).replace(tzinfo=None))
            except ValueError:
                pass
    for q in queue:
        if q.get("tg_published_at"):
            try:
                pub_times.append(datetime.fromisoformat(q["tg_published_at"]).replace(tzinfo=None))
            except ValueError:
                pass
    last_published_at = max(pub_times) if pub_times else None

    first_item = queue[ordered_indices[0]]
    first_is_urgent = first_item.get("is_urgent", False)
    required_gap = URGENT_GAP_SECONDS if first_is_urgent else NORMAL_GAP_SECONDS
    is_waiting_gap = last_published_at and (now - last_published_at).total_seconds() < required_gap

    if is_waiting_gap:
        remaining_min = int((required_gap - (now - last_published_at).total_seconds()) // 60)
        label = "URGENT" if first_is_urgent else "normal"
        logger.info(f"Waiting {remaining_min}m before next {label} post (pending: {len(pending_indices)}).")

        if ADMIN_CHAT_ID and admin_drafts_today < MAX_ADMIN_DRAFTS_PER_DAY and not first_item.get("sent_to_admin", False):
            draft_caption = (
                f"📌 [مسودة للجدولة]\n\n"
                f"{first_item['icon']} [{first_item['status']}] {first_item['title_ar']}\n\n"
                f"{first_item['post_body']}\n\n"
                f"#أنمي #أخبار_الأنمي #AniScoop #AnimeNews"
            )
            try:
                img_url = first_item.get("image_url")
                if img_url:
                    if len(draft_caption) <= 1024:
                        await bot.send_photo(chat_id=ADMIN_CHAT_ID, photo=img_url, caption=draft_caption)
                    else:
                        await bot.send_photo(chat_id=ADMIN_CHAT_ID, photo=img_url)
                        await bot.send_message(chat_id=ADMIN_CHAT_ID, text=draft_caption)
                else:
                    await bot.send_message(chat_id=ADMIN_CHAT_ID, text=draft_caption)

                sent_item = queue.pop(ordered_indices[0])
                save_queue(queue)
                history.append({
                    "link": sent_item["link"],
                    "title_en": sent_item["title_en"],
                    "title_ar": sent_item["title_ar"],
                    "status": "أُرسل للأدمن",
                    "sent_to_admin_at": now.isoformat(),
                })
                save_history(history)
                logger.info(f"Sent draft to admin ({admin_drafts_today + 1}/{MAX_ADMIN_DRAFTS_PER_DAY}): {sent_item['title_ar']}")
            except Exception as e:
                logger.error(f"Failed to send draft to admin: {e}")
        return

    candidates = [queue[i] for i in ordered_indices]
    published_any = False

    for item in candidates:
        if item not in queue:
            continue

        image_url = item.get("image_url")
        is_urgent = item.get("is_urgent", False)
        allow_solo = is_high_priority_news(item)

        if image_url and not item.get("image_verified"):
            safe, quota_err = check_image_safety(image_url)
            if safe:
                item["image_verified"] = True
                save_queue(queue)
            elif quota_err:
                logger.warning(f"Image safety check hit quota/network error for '{item['title_ar']}'; keeping queued.")
                continue
            else:
                logger.warning(f"Candidate image failed safety check for '{item['title_ar']}'.")
                if allow_solo:
                    logger.info("Proceeding with SOLO COVER exception (dropping unsafe raw image).")
                    image_url = None
                    item["image_url"] = None
                else:
                    item["retries"] = item.get("retries", 0) + 1
                    if item["retries"] >= MAX_RETRIES:
                        item["queue_state"] = "rejected_image"
                    save_queue(queue)
                    continue

        if not image_url and not allow_solo:
            continue

        slide_payload = _build_news_payload_for_slides({**item, "image_url": image_url})
        item_out_dir = SLIDES_WORK_DIR / f"item_{abs(hash(item['link'])) % 1000000}"

        try:
            slide_paths, mode = await asyncio.to_thread(
                export_slides_png,
                slide_payload,
                out_dir=item_out_dir,
            )
        except Exception as e:
            retries = item.get("retries", 0) + 1
            item["retries"] = retries
            logger.warning(f"Slide export failed (retry {retries}/{MAX_RETRIES}) for '{item['title_ar']}': {e}")
            if retries >= MAX_RETRIES:
                item["queue_state"] = "failed_slides"
            save_queue(queue)
            continue

        full_caption_html = (
            f"{item['icon']} <b>[{html.escape(item['status'])}] {html.escape(item['title_ar'])}</b>\n\n"
            f"{html.escape(item['post_body'])}\n\n"
            f"#أنمي #أخبار_الأنمي #AniScoop #AnimeNews"
        )
        plain_caption = (
            f"{item['icon']} [{item['status']}] {item['title_ar']}\n\n"
            f"{item['post_body']}\n\n"
            f"#أنمي #أخبار_الأنمي #AniScoop #AnimeNews"
        )

        try:
            await _send_telegram_slides(bot, TELEGRAM_CHANNEL_ID, slide_paths, full_caption_html, plain_caption)
        except Exception as e:
            retries = item.get("retries", 0) + 1
            item["retries"] = retries
            if retries >= MAX_RETRIES:
                item["queue_state"] = "failed"
                logger.error(f"Telegram media failed permanently for '{item['title_ar']}': {e}")
            else:
                logger.warning(f"Telegram media failed (retry {retries}/{MAX_RETRIES}) for '{item['title_ar']}': {e}")
            save_queue(queue)
            continue

        item["tg_published"] = True
        item["tg_published_at"] = now.isoformat()
        item["media_mode"] = mode
        item["exported_slides"] = [str(p) for p in slide_paths]
        save_queue(queue)
        published_any = True

        if not (IG_USER_ID and IG_ACCESS_TOKEN):
            logger.warning("IG_USER_ID or IG_ACCESS_TOKEN missing; finalizing as Telegram-only.")
            _finalize_item(queue, history, item, False, item["tg_published_at"], mode=mode, ig_error="missing credentials")
            break

        ig_published, ig_err, blocked = publish_to_instagram_slides(slide_paths, image_url, plain_caption)
        if not ig_published:
            await _notify_admin_ig_error(bot, item["title_ar"], ig_err)
            item["ig_retries"] = item.get("ig_retries", 0) + 1
            item["last_ig_error"] = ig_err
            if blocked or item["ig_retries"] >= MAX_RETRIES:
                _finalize_item(queue, history, item, False, item["tg_published_at"], mode=mode, ig_error=ig_err)
                logger.warning(f"Instagram finalized as failed ({ig_err}) for '{item['title_ar']}'.")
            else:
                save_queue(queue)
                logger.warning(
                    f"Instagram publish failed ({item['ig_retries']}/{MAX_RETRIES}) for '{item['title_ar']}'; "
                    f"will retry IG only on next cycle."
                )
            break

        _finalize_item(queue, history, item, True, item["tg_published_at"], mode=mode)
        tag = "🚨 URGENT" if is_urgent else "✅ Normal"
        logger.info(
            f"{tag} Published ({mode}, {len(slide_paths)} slide(s)) to Telegram & Instagram: "
            f"{item['title_ar']} (Remaining: {len(queue)})"
        )
        break

    if not published_any:
        logger.warning("No queued item could be published in this cycle.")


def main():
    logger.info("AniScoop Bot cycle started!")
    logger.info(
        f"Check: {CHECK_INTERVAL_SECONDS // 60}m | Normal gap: {NORMAL_GAP_SECONDS // 60}m | "
        f"Urgent gap: {URGENT_GAP_SECONDS // 60}m | Admin draft cap: {MAX_ADMIN_DRAFTS_PER_DAY} | "
        f"Min hype: {MIN_HYPE_SCORE}"
    )

    run_once = os.getenv("RUN_ONCE", "false").lower() == "true"

    if run_once:
        try:
            collect_news_to_queue()
            asyncio.run(process_queue())
        except Exception as e:
            logger.error(f"Cycle error: {e}")
    else:
        while True:
            try:
                collect_news_to_queue()
                asyncio.run(process_queue())
            except Exception as e:
                logger.error(f"Cycle error: {e}")
            time.sleep(CHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()