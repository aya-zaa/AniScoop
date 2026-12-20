import os
import json
import time
import asyncio
import base64
import logging
from datetime import datetime
import feedparser
import requests
from bs4 import BeautifulSoup
from telegram import Bot
from dotenv import load_dotenv
from groq import Groq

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
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

# Optional Instagram Graph API credentials.
IG_USER_ID = os.getenv("IG_USER_ID")
IG_ACCESS_TOKEN = os.getenv("IG_ACCESS_TOKEN")

HISTORY_FILE = "anime_history.json"
QUEUE_FILE = "anime_queue.json"

ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")

# Scheduling and retry constants.
CHECK_INTERVAL_SECONDS = 600
NORMAL_GAP_SECONDS = 5400
URGENT_GAP_SECONDS = 180
MAX_ADMIN_DRAFTS_PER_DAY = 2
MAX_RETRIES = 3

client = Groq(api_key=GROQ_API_KEY)

# Ordered LLM fallback chain for news analysis and Arabic copywriting.
TEXT_MODELS = [
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
]

VISION_MODEL = "qwen/qwen3.8-27b"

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
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_history():
    return load_json(HISTORY_FILE, [])


def save_history(history):
    save_json(HISTORY_FILE, history[-200:])


def load_queue():
    return load_json(QUEUE_FILE, [])


def save_queue(queue):
    save_json(QUEUE_FILE, queue)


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
            if is_image_safe(url):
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


def is_image_safe(image_url):
    if not image_url:
        return False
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

        response = client.chat.completions.create(
            model=VISION_MODEL,
            messages=[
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
            ],
            max_tokens=150,
        )
        raw = response.choices[0].message.content.strip()
        start = raw.find("{")
        end = raw.rfind("}") + 1
        result = json.loads(raw[start:end])
        is_safe = bool(result.get("safe", False))
        if not is_safe:
            logger.info("Image rejected by safety filter (suggestive/NSFW detected).")
        return is_safe
    except Exception as e:
        logger.warning(f"Image safety check failed: {e}")
        return False


# ---------- AI News Analysis & Arabic Post Generation ----------
def analyze_and_write_post(title, summary, recent_history):
    recent_titles = "\n".join(
        [f"- [{h.get('status', '')}] {h.get('title_en', h.get('title_ar', ''))}" for h in recent_history[-15:]]
    )

    prompt = f"""
You are a professional anime news editor for an Arabic Telegram and Instagram channel called AniScoop.
Analyze the English news article below, compare it against recently published news, and return ONLY a valid JSON object matching this exact schema:

{{
  "should_publish": true or false,
  "is_update": true or false,
  "is_urgent": true or false,
  "status": "رسمي" or "إشاعة / غير رسمي" or "تأكيد / تحديث",
  "title_ar": "Catchy, concise Arabic title",
  "post_text": "Well-formatted Arabic post body (80 to 130 words) divided into short paragraphs separated by blank lines (\\n\\n). You may use brief bullet points with '• ' for key facts (cast, date, studio, song/band). No URLs."
}}

STRICT RULES:
1. NEVER write placeholders like "(اسم الفرقة إذا متوفر)", "[insert]", "TBD", or mention missing info. If a detail is NOT in the provided text, OMIT it completely.
2. Only state facts directly present in the article text below. Do NOT invent dates, studios, cast members, or events.
3. If the article is an ad, merchandise promo, minor review, or duplicate with NO new facts: set should_publish = false.
4. If the article mentions an anime from the recent list WITH new info: set should_publish = true, is_update = true, and status = "تأكيد / تحديث".
5. Set "is_urgent" to true ONLY for major breaking news (major season announcement, sudden delay/cancellation, blockbuster trailer/release date). Otherwise false.
6. If it is a leak/unconfirmed rumor: set status = "إشاعة / غير رسمي". If official: set status = "رسمي".
7. ALWAYS write "title_ar" and "post_text" in Arabic.

Recently published news:
{recent_titles if recent_titles else "No previous news yet."}

New article (English):
Title: {title}
Content: {summary}
"""

    last_error = None
    for model_name in TEXT_MODELS:
        try:
            logger.info(f"Trying model: {model_name}")
            response = client.chat.completions.create(
                model=model_name,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=2000,
            )
            raw_text = response.choices[0].message.content.strip()
            start = raw_text.find("{")
            end = raw_text.rfind("}") + 1
            return json.loads(raw_text[start:end])
        except Exception as e:
            last_error = e
            logger.warning(f"Model {model_name} failed, switching to next... ({e})")
            continue

    raise RuntimeError(f"All models failed. Last error: {last_error}")


# ---------- Instagram Publisher ----------
def publish_to_instagram(image_url, caption, max_attempts=2):
    if not (IG_USER_ID and IG_ACCESS_TOKEN and image_url):
        return False

    for attempt in range(1, max_attempts + 1):
        try:
            create_url = f"https://graph.facebook.com/v27.0/{IG_USER_ID}/media"
            payload = {
                "image_url": image_url,
                "caption": caption,
                "access_token": IG_ACCESS_TOKEN,
            }
            r1 = requests.post(create_url, data=payload, timeout=30).json()
            creation_id = r1.get("id")
            if not creation_id:
                logger.warning(f"Instagram container failed (attempt {attempt}/{max_attempts}): {r1}")
                continue

            time.sleep(3)

            publish_url = f"https://graph.facebook.com/v27.0/{IG_USER_ID}/media_publish"
            r2 = requests.post(
                publish_url,
                data={"creation_id": creation_id, "access_token": IG_ACCESS_TOKEN},
                timeout=30,
            ).json()
            if "id" in r2:
                logger.info(f"Published to Instagram! ID: {r2['id']}")
                return True
            logger.warning(f"Instagram publish failed (attempt {attempt}/{max_attempts}): {r2}")
        except Exception as e:
            logger.warning(f"Instagram error (attempt {attempt}/{max_attempts}): {e}")
        time.sleep(2)

    return False


# ---------- Step 1: Collect & Queue New News (Oldest -> Newest) ----------
def collect_news_to_queue():
    history = load_history()
    queue = load_queue()

    known_links = {item["link"] for item in history} | {item["link"] for item in queue}
    added_count = 0

    for url in RSS_FEEDS:
        try:
            feed = feedparser.parse(url)
            for entry in reversed(feed.entries[:5]):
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
                ai_data = analyze_and_write_post(title, article_content, history)

                if not ai_data.get("should_publish", False):
                    logger.info("Skipped (duplicate or irrelevant)")
                    history.append({"link": link, "title_en": title, "status": "تخطي"})
                    known_links.add(link)
                    save_history(history)
                    continue

                # Require a verified safe image before persisting an item in the queue.
                safe_image_url = get_best_safe_image(entry, title, max_search_rounds=3)
                if not safe_image_url:
                    logger.warning(f"Not queuing (no safe image found): {title[:60]}")
                    history.append({
                        "link": link,
                        "title_en": title,
                        "status": "تخطي - بلا صورة",
                    })
                    known_links.add(link)
                    save_history(history)
                    continue

                status_tag = ai_data.get("status", "رسمي")
                is_urgent = bool(ai_data.get("is_urgent", False))
                icon = "🚨" if is_urgent or "تحديث" in status_tag or "تأكيد" in status_tag else ("👀" if "إشاعة" in status_tag else "🔥")
                title_ar = ai_data.get("title_ar", title)
                post_body = ai_data.get("post_text", "")

                queue.append({
                    "link": link,
                    "title_en": title,
                    "title_ar": title_ar,
                    "status": status_tag,
                    "icon": icon,
                    "post_body": post_body,
                    "image_url": safe_image_url,
                    "is_urgent": is_urgent,
                    "queue_state": "pending",
                    "retries": 0,
                    "ig_retries": 0,
                    "source_excerpt": article_content[:400],
                    "queued_at": datetime.now().isoformat(),
                })
                known_links.add(link)
                added_count += 1
                save_queue(queue)
                logger.info(f"Added to queue ({len(queue)} waiting, urgent={is_urgent}): {title_ar}")

        except Exception as e:
            logger.error(f"Feed error ({url}): {e}")

    if added_count:
        logger.info(f"Total newly queued: {added_count}")


# ---------- Step 2: Publish Next Due Item from Queue ----------
async def process_queue():
    queue = load_queue()
    if not queue:
        return

    history = load_history()

    # Drop legacy queued items that have no image so they never fall back to text-only posts.
    cleaned_queue = []
    dropped_no_img = 0
    for item in queue:
        if item.get("queue_state", "pending") == "pending" and not item.get("image_url"):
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

    pending_indices = [
        i for i, item in enumerate(queue)
        if item.get("queue_state", "pending") == "pending" and item.get("image_url")
    ]
    if not pending_indices:
        logger.info("No pending items with images in queue.")
        return

    now = datetime.now()
    bot = Bot(token=TELEGRAM_BOT_TOKEN)

    today_str = now.date().isoformat()
    admin_drafts_today = sum(
        1 for h in history
        if h.get("status") == "أُرسل للأدمن"
        and h.get("sent_to_admin_at", "").startswith(today_str)
    )

    # Prioritize urgent items first while preserving FIFO order within each tier.
    ordered_indices = sorted(
        pending_indices,
        key=lambda i: (0 if queue[i].get("is_urgent", False) else 1, i),
    )

    last_published_at = None
    for h in reversed(history):
        if h.get("status") not in ("تخطي", "تخطي - بلا صورة", "تجاهل - بلا صورة محفوظة", "أُرسل للأدمن") and h.get("published_at"):
            last_published_at = datetime.fromisoformat(h["published_at"])
            break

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
                img_url = first_item["image_url"]
                if len(draft_caption) <= 1024:
                    await bot.send_photo(chat_id=ADMIN_CHAT_ID, photo=img_url, caption=draft_caption)
                else:
                    await bot.send_photo(chat_id=ADMIN_CHAT_ID, photo=img_url)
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

    # Iterate by unique item reference so popping never shifts remaining candidates.
    candidates = [queue[i] for i in ordered_indices]
    published_any = False

    for item in candidates:
        if item not in queue:
            continue

        image_url = item.get("image_url")
        is_urgent = item.get("is_urgent", False)

        if not image_url or not is_image_safe(image_url):
            logger.warning(f"Skipping candidate (unsafe or missing image): {item['title_ar']}")
            item["retries"] = item.get("retries", 0) + 1
            if item["retries"] >= MAX_RETRIES:
                item["queue_state"] = "rejected_image"
            save_queue(queue)
            continue

        full_caption = (
            f"{item['icon']} <b>[{item['status']}] {item['title_ar']}</b>\n\n"
            f"{item['post_body']}\n\n"
            f"#أنمي #أخبار_الأنمي #AniScoop #AnimeNews"
        )
        ig_caption = (
            f"{item['icon']} [{item['status']}] {item['title_ar']}\n\n"
            f"{item['post_body']}\n\n"
            f"#أنمي #أخبار_الأنمي #AniScoop #AnimeNews"
        )

        # Publish photo-only to Telegram; never fall back to text-only sendMessage.
        tg_published = False
        try:
            if len(full_caption) <= 1024:
                await bot.send_photo(
                    chat_id=TELEGRAM_CHANNEL_ID,
                    photo=image_url,
                    caption=full_caption,
                    parse_mode="HTML",
                )
            else:
                await bot.send_photo(chat_id=TELEGRAM_CHANNEL_ID, photo=image_url)
                await bot.send_message(
                    chat_id=TELEGRAM_CHANNEL_ID,
                    text=full_caption,
                    parse_mode="HTML",
                )
            tg_published = True
        except Exception as e:
            retries = item.get("retries", 0) + 1
            item["retries"] = retries
            if retries >= MAX_RETRIES:
                item["queue_state"] = "failed"
                logger.error(f"Telegram photo failed permanently for '{item['title_ar']}': {e}")
            else:
                logger.warning(f"Telegram photo failed (retry {retries}/{MAX_RETRIES}) for '{item['title_ar']}': {e}")
            save_queue(queue)
            continue

        if not (IG_USER_ID and IG_ACCESS_TOKEN):
            logger.warning("IG_USER_ID or IG_ACCESS_TOKEN missing; skipping Instagram publish.")
            continue

        ig_published = publish_to_instagram(image_url, ig_caption)
        if not ig_published:
            logger.warning(f"Instagram publish failed for '{item['title_ar']}', trying next candidate.")
            item["ig_retries"] = item.get("ig_retries", 0) + 1
            if item["ig_retries"] >= MAX_RETRIES:
                item["queue_state"] = "ig_failed"
            save_queue(queue)
            continue

        queue.remove(item)
        save_queue(queue)

        tag = "🚨 URGENT" if is_urgent else "✅ Normal"
        logger.info(f"{tag} Published to Telegram & Instagram: {item['title_ar']} (Remaining: {len(queue)})")

        history.append({
            "link": item["link"],
            "title_en": item["title_en"],
            "title_ar": item["title_ar"],
            "status": item["status"],
            "is_urgent": is_urgent,
            "tg_published": tg_published,
            "ig_published": ig_published,
            "published_at": now.isoformat(),
        })
        save_history(history)
        published_any = True
        break

    if not published_any:
        logger.warning("No queued item could be published to both Telegram and Instagram in this cycle.")


def main():
    logger.info("AniScoop Bot cycle started!")
    logger.info(
        f"Check: {CHECK_INTERVAL_SECONDS // 60}m | Normal gap: {NORMAL_GAP_SECONDS // 60}m | "
        f"Urgent gap: {URGENT_GAP_SECONDS // 60}m | Admin draft cap: {MAX_ADMIN_DRAFTS_PER_DAY}"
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