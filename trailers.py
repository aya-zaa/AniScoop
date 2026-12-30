#!/usr/bin/env python3
"""
AniScoop Trailers — نشر الإعلانات التشويقية (Trailer / Teaser / PV) تلقائياً.
"""
import argparse
import asyncio
import base64
import glob
import html
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

import requests
from dotenv import load_dotenv

import video_ai
from log_scrub import install_log_scrub, scrub_text
from text_wrap import wrap_text

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("AniScoop.Trailers")
install_log_scrub()

load_dotenv()


def _env_float(name, default):
    try:
        return float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)


def _env_int(name, default):
    return int(_env_float(name, default))


# ============================== Credentials ==============================
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID")
TELEGRAM_CHANNEL_USERNAME = os.getenv("TELEGRAM_CHANNEL_USERNAME", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
IG_USER_ID = os.getenv("IG_USER_ID")
IG_ACCESS_TOKEN = os.getenv("IG_ACCESS_TOKEN")
IG_API_VERSION = os.getenv("IG_API_VERSION", "v27.0")
YT_COOKIES_FILE = os.getenv("YT_COOKIES_FILE", "")

# ============================== Files ==============================
QUEUE_FILE = "trailer_queue.json"
HISTORY_FILE = "trailer_history.json"
SOURCES_FILE = "trailer_sources.json"
PREVIEW_DIR = "trailer_preview"

# ============================== Scheduling ==============================
TIMEZONE = os.getenv("TRAILER_TIMEZONE", "Africa/Algiers")
MIN_GAP_SECONDS = int(_env_float("TRAILER_MIN_GAP_HOURS", 3) * 3600)
GAP_SLACK_SECONDS = 15 * 60
MAX_PER_DAY = _env_int("TRAILER_MAX_PER_DAY", 3)
ACTIVE_START_HOUR = _env_int("TRAILER_ACTIVE_START", 9)
# End at midnight so a trailer still waiting after 23:00 (e.g. the delayed
# backup slot at 23:35) publishes instead of losing the whole slot.
ACTIVE_END_HOUR = _env_int("TRAILER_ACTIVE_END", 24)
QUEUE_MAX = 12
ITEM_TTL_HOURS = 24 * 7
STALE_PRIORITY_HOURS = 24
SCAN_PER_SOURCE = 15
MAX_PUBLISH_ATTEMPTS_PER_RUN = 2
MAX_RETRIES = 3
HISTORY_KEEP = 2000  # seen ids must outlive channel scan window

# ============================== Video limits ==============================
MIN_VIDEO_SECONDS = 10
MAX_VIDEO_SECONDS = _env_int("TRAILER_MAX_SECONDS", 180)
IG_REEL_MAX_SECONDS = _env_int("TRAILER_IG_REEL_MAX_SECONDS", 180)
TG_MAX_BYTES = 48 * 1024 * 1024
IG_MAX_BYTES = 280 * 1024 * 1024

# reel (الافتراضي) | announce | off
IG_MODE = os.getenv("TRAILER_IG_MODE", "reel").lower()
# افتراضياً true لإنستغرام: خلفية سوداء 9:16 مع نص خارج الفيديو (بينما تيليغرام يبقى كما هو)
IG_VERTICAL = os.getenv("TRAILER_IG_VERTICAL", "true").lower() == "true"

TEXT_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
VISION_MODEL = os.getenv("TRAILER_VISION_MODEL", "qwen/qwen3.8-27b")

DEFAULT_SOURCES = [
    {"name": "Crunchyroll", "handle": "@Crunchyroll"},
    {"name": "Netflix Anime", "handle": "@NetflixAnime"},
    {"name": "Aniplex USA", "channel_id": "UCDb0peSmF5rLX7BvuTcJfCw"},
]

SUB_STYLE = (
    "FontName=Noto Sans Arabic,FontSize=19,Bold=1,PrimaryColour=&H00FFFFFF,"
    "OutlineColour=&H00000000,BackColour=&H80000000,BorderStyle=1,"
    "Outline=1.8,Shadow=0,Alignment=2,MarginV=22"
)

TRAILER_RE = re.compile(
    r"(?:\b(?:trailer|teaser|pv|promotional video|promo video|announcement|special video)\b|予告|特報|ティザー|本PV|第\d+弾PV)",
    re.I,
)
EXCLUDE_RE = re.compile(
    r"(\b(episode|ep\.?\s?\d+|opening|ending|creditless|reaction|review|recap|amv|unboxing|"
    r"interview|livestream|live stream|panel|behind the scenes|making of|top \d+|ranking|"
    r"compilation|shorts?|dub|dubbed|clip|merch|cm)\b|#shorts|ショート|切り抜き|番宣|CM)",
    re.I,
)

DRY_RUN = False
_MEM_STORE = {}


# ============================== Errors ==============================
class YouTubeBlocked(Exception):
    pass


class RejectedVideo(Exception):
    label = "رُفض"


class UnsafeVideo(RejectedVideo):
    label = "رُفض - محتوى غير آمن"


class BadDuration(RejectedVideo):
    label = "رُفض - مدة غير مناسبة"


class TransientError(Exception):
    pass


# ============================== JSON / time helpers ==============================
def load_json(path, default):
    if DRY_RUN and path in _MEM_STORE:
        return json.loads(_MEM_STORE[path])
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, list) or not all(
                isinstance(x, dict) for x in data):
            raise ValueError("state is not a list of objects")
        return data
    except Exception as e:
        try:
            os.replace(path, f"{path}.corrupt")
        except OSError:
            pass
        raise RuntimeError(
            f"Corrupt bot state {path} ({e}); kept as {path}.corrupt, "
            "refusing to publish from a reset state") from e


def save_json(path, data):
    if DRY_RUN:
        _MEM_STORE[path] = json.dumps(data, ensure_ascii=False)
        return
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_queue():
    return load_json(QUEUE_FILE, [])


def save_queue(q):
    save_json(QUEUE_FILE, q)


def load_history():
    return load_json(HISTORY_FILE, [])


def save_history(h):
    save_json(HISTORY_FILE, h[-HISTORY_KEEP:])


def ensure_state_files():
    for path in (QUEUE_FILE, HISTORY_FILE):
        if not os.path.exists(path):
            save_json(path, [])


ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")


def _alert_admin(text):
    if DRY_RUN or not (TELEGRAM_BOT_TOKEN and ADMIN_CHAT_ID):
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data={"chat_id": ADMIN_CHAT_ID, "text": text[:3500]},
            timeout=15)
    except Exception as e:
        logger.warning(f"Admin alert failed: {scrub_text(e)}")


def now_local():
    return datetime.now(ZoneInfo(TIMEZONE))


def parse_ts(value):
    if not value:
        return None
    try:
        d = datetime.fromisoformat(value)
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=ZoneInfo(TIMEZONE))
    return d


def extract_json(raw, opener="{"):
    closer = "}" if opener == "{" else "]"
    start = raw.find(opener)
    end = raw.rfind(closer) + 1
    if start < 0 or end <= start:
        raise ValueError("no JSON found in model output")
    return json.loads(raw[start:end])



# Fixed Arabic terminology for anime news. Literal machine translation turns
# "trailer" into «مقطورة» (a towed trailer) — never acceptable in a post.
ARABIC_TERMS_GLOSSARY = """Arabic terminology (mandatory, never translate literally):
- trailer = إعلان ترويجي (or تريلر). NEVER مقطورة.
- teaser = إعلان تشويقي. PV / promotional video = فيديو ترويجي.
- key visual = صورة رئيسية (كي فيجوال). poster = بوستر.
- season = موسم. cour = كور (جزء من الموسم). split cour = موسم من جزأين.
- cast / voice cast = طاقم الأداء الصوتي. voice actor = مؤدي صوت.
- staff = طاقم العمل. director = مخرج. studio = استوديو.
- premiere = العرض الأول. air date = موعد العرض (never تاريخ الهواء).
- sequel = تكملة. prequel = عمل سابق. remake = إعادة إنتاج.
- spin-off = عمل فرعي. adaptation = اقتباس. original anime = أنمي أصلي.
- opening theme = أغنية الافتتاحية. ending theme = أغنية الختامية.
- simulcast = بث متزامن. streaming = بث عبر المنصات. dub = دبلجة.
- arc = أرك. filler = حلقات فلر. finale = الحلقة الأخيرة.
- light novel = رواية خفيفة. figure = مجسم. merchandise = منتجات.
- Keep anime, character and studio names in Latin letters."""

_TERM_FIXES = [
    # trailer mistranslated as a towed vehicle, with prefixes/suffixes
    (r"المقطورات", "الإعلانات الترويجية"),
    (r"المقطورة", "الإعلان الترويجي"),
    (r"مقطورات", "إعلانات ترويجية"),
    (r"مقطورة", "إعلان ترويجي"),
    (r"إعلان الإعلان الترويجي", "الإعلان الترويجي"),
    (r"(الإعلان الترويجي) الجديدة", r"\1 الجديد"),
    (r"(إعلان ترويجي) جديدة", r"\1 جديد"),
    (r"(الإعلان الترويجي الجديد) أُطلقت", r"\1 أُطلق"),
    (r"شريط(?:ًا|ا)? دعائي(?:ًا|ا)?", "إعلان ترويجي"),
    (r"عرض(?:ًا|ا)? دعائي(?:ًا|ا)?", "إعلان ترويجي"),
    (r"طاقم الصوت", "طاقم الأداء الصوتي"),
    (r"تاريخ الهواء", "موعد العرض"),
    (r"موضوع الافتتاح", "أغنية الافتتاحية"),
    (r"موضوع النهاية", "أغنية الختامية"),
    (r"المرئي الرئيسي", "الصورة الرئيسية"),
    (r"التصور الرئيسي", "الصورة الرئيسية"),
]


def fix_arabic_terms(text):
    """Last line of defence: correct literal mistranslations before
    anything reaches Telegram/Instagram, even if the model wrote them."""
    out = text or ""
    for pattern, repl in _TERM_FIXES:
        out = re.sub(pattern, repl, out)
    return out


def _clean_title_ar(title_ar, kind):
    t = (title_ar or "").strip()
    k = (kind or "").strip()
    t = re.sub(r"^\s*\[[^\]]+\]\s*", "", t).strip()
    if k:
        t = re.sub(r"\s*[-–—|:]\s*" + re.escape(k) + r"\s*$", "", t).strip()
    return fix_arabic_terms(t or (title_ar or "").strip())


def _escape_drawtext(text):
    s = (text or "").replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")
    s = s.replace("\n", " ").replace("%", "\\%")
    return s


# ============================== Groq (text + vision) ==============================
_groq = None


def groq_client():
    global _groq
    if _groq is None:
        from groq import Groq
        _groq = Groq(api_key=GROQ_API_KEY, timeout=60, max_retries=0)
    return _groq


OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
OPENROUTER_TEXT_MODELS = [
    m.strip() for m in os.getenv(
        "OPENROUTER_TEXT_MODELS",
        "openrouter/free,meta-llama/llama-3.3-70b-instruct:free,"
        "qwen/qwen3-next-80b-a3b-instruct:free").split(",") if m.strip()
]


def llm(prompt, max_tokens=2000):
    """Video AI routing: Gemini first (its own quota, separate from the
    news pipeline), then the legacy Groq -> OpenRouter chain. Without a
    GEMINI_API_KEY the behaviour is exactly as before the split."""
    if video_ai.is_configured():
        try:
            return video_ai.llm_video(prompt, max_tokens=max_tokens)
        except Exception as e:
            logger.warning(f"Gemini video AI failed, falling back: {e}")
    last = None
    providers = [("Groq", groq_client, TEXT_MODELS)]
    dead = getattr(llm, "_dead_providers", None)
    if dead is None:
        dead = llm._dead_providers = set()
    if OPENROUTER_API_KEY:
        def _openrouter():
            from openai import OpenAI
            return OpenAI(base_url="https://openrouter.ai/api/v1", timeout=60, max_retries=0,
                          api_key=OPENROUTER_API_KEY,
                          default_headers={
                              "HTTP-Referer": "https://github.com/aya-zaa/AniScoop",
                              "X-Title": "AniScoop"})
        providers.append(("OpenRouter", _openrouter, OPENROUTER_TEXT_MODELS))
    for provider_name, make_client, models in providers:
        if provider_name in dead:
            continue
        for model in models:
            try:
                r = make_client().chat.completions.create(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=max_tokens,
                )
                content = (r.choices[0].message.content or "").strip()
                if content:
                    return content
                raise ValueError("empty response")
            except Exception as e:
                last = e
                logger.warning(f"{provider_name} model {model} failed: {e}")
                if any(k in str(e) for k in ("429", "401", "403")):
                    dead.add(provider_name)  # quota/auth: stop this run
                    break
    raise RuntimeError(f"All text models failed: {last}")


def vision_is_safe(data: bytes, content_type="image/jpeg"):
    """Gemini (video quota) first, legacy Groq vision as fallback.
    One pass per provider: retrying a quota-exhausted provider only
    burns more quota (that is what stalled run #64)."""
    verdict = video_ai.vision_is_safe(data, content_type)
    if verdict is not None:
        return verdict
    return _vision_is_safe_once(data, content_type)


def _vision_is_safe_once(data: bytes, content_type="image/jpeg"):
    try:
        b64 = base64.b64encode(data).decode("utf-8")
        r = groq_client().chat.completions.create(
            model=VISION_MODEL,
            messages=[{
                "role": "user",
                "content": [
                    {"type": "text", "text": (
                        "Inspect this anime image (a video frame or thumbnail) strictly for a "
                        "family-friendly audience. Reply with ONLY a JSON object: {\"safe\": true} "
                        "or {\"safe\": false}. Set safe to false if it contains any nudity, revealing "
                        "outfits, suggestive poses, ecchi, fanservice, sexually suggestive themes, "
                        "gore, or explicit content.")},
                    {"type": "image_url", "image_url": {"url": f"data:{content_type};base64,{b64}"}},
                ],
            }],
            max_tokens=150,
        )
        result = extract_json(r.choices[0].message.content.strip())
        return result.get("safe") is True  # "false" string is truthy
    except Exception as e:
        logger.warning(f"Vision safety check failed: {e}")
        return None


# ============================== YouTube (yt-dlp) ==============================
def _is_bot_block(msg):
    low = str(msg).lower()
    return any(k in low for k in (
        "not a bot", "sign in to confirm", "confirm you're not",
        "please sign in", "login required", "age-restricted",
        "http error 403"))


def ydl_base_opts():
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30, "retries": 3}
    if YT_COOKIES_FILE and os.path.exists(YT_COOKIES_FILE):
        tmp = os.path.join(tempfile.gettempdir(), "yt_cookies_copy.txt")
        shutil.copyfile(YT_COOKIES_FILE, tmp)
        opts["cookiefile"] = tmp
    return opts


def load_sources():
    """Config file, not bot state: it is a dict with a channels list.

    The state loader above only accepts a list of objects and would
    (wrongly) treat this config as corrupt state, killing the whole
    trailer cycle. Parse it on its own terms and fall back to the
    built-in sources if it is missing or malformed.
    """
    try:
        with open(SOURCES_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return DEFAULT_SOURCES
    except Exception as e:
        logger.warning("trailer_sources.json unreadable (%s); "
                       "using built-in sources", e)
        return DEFAULT_SOURCES
    channels = data.get("channels") if isinstance(data, dict) else None
    valid = [c for c in (channels or [])
             if isinstance(c, dict) and (c.get("handle") or c.get("channel_id"))]
    if not valid:
        logger.warning("trailer_sources.json has no valid channels; "
                       "using built-in sources")
        return DEFAULT_SOURCES
    return valid


def source_url(src):
    if src.get("channel_id"):
        return f"https://www.youtube.com/channel/{src['channel_id']}/videos"
    handle = src.get("handle", "").lstrip("@")
    return f"https://www.youtube.com/@{handle}/videos"


def list_channel_videos(src, limit=SCAN_PER_SOURCE):
    from yt_dlp import YoutubeDL
    opts = ydl_base_opts()
    opts.update({"extract_flat": True, "playlistend": limit, "skip_download": True, "noplaylist": False})
    with YoutubeDL(opts) as ydl:
        info = ydl.extract_info(source_url(src), download=False)
    entries = [e for e in (info or {}).get("entries", []) if e and e.get("id")]
    return entries[:limit]


def fetch_video_meta(video_id):
    from yt_dlp import YoutubeDL
    opts = ydl_base_opts()
    opts["skip_download"] = True
    try:
        with YoutubeDL(opts) as ydl:
            return ydl.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False)
    except Exception as e:
        if _is_bot_block(e):
            raise YouTubeBlocked(str(e))
        raise


def pick_sub_track(meta):
    subs = {k: v for k, v in (meta.get("subtitles") or {}).items() if k != "live_chat"}
    ar = [k for k in subs if k.lower().split("-")[0] == "ar"]
    if ar:
        return "official_ar", sorted(ar)[0]
    en = [k for k in subs if k.lower().split("-")[0] == "en"]
    if en:
        return "translate_en", ("en" if "en" in en else sorted(en)[0])
    return "none", None


def best_thumbnail(video_id):
    for name in ("maxresdefault", "sddefault", "hqdefault"):
        url = f"https://i.ytimg.com/vi/{video_id}/{name}.jpg"
        try:
            r = requests.get(url, timeout=10)
            if r.status_code == 200 and len(r.content) > 5000:
                return url, r.content
        except Exception:
            continue
    return None, None


# ============================== AI: analysis + Arabic copy ==============================
def analyze_trailer(meta, recent_history):
    recent = "\n".join(
        f"- [{h.get('status', '')}] {h.get('title_en', '')}" for h in recent_history[-25:]
    ) or "No previous trailers yet."
    description = re.sub(r"https?://\S+", "", meta.get("description") or "")[:1500]
    prompt = f"""
You are a professional anime editor for an Arabic Telegram and Instagram channel called AniScoop.
Decide whether the YouTube video below is an OFFICIAL promotional trailer worth publishing, rate its mainstream popularity, and write a clean Arabic post modeled after top anime news pages.
Return ONLY a valid JSON object with this exact schema:

{{
  "should_publish": true or false,
  "kind": "تريلر رسمي" or "عرض تشويقي" or "إعلان ترويجي" or "إعلان رسمي",
  "popularity_score": 1 to 10 integer,
  "hype_score": 1 to 10 integer,
  "title_ar": "Catchy, concise Arabic title WITHOUT brackets or kind labels. Keep the anime's official English/romaji name in Latin letters.",
  "hook_ar": "Very short Arabic hook for the first seconds of an Instagram Reel, 3 to 7 words, punchy and honest (no clickbait, no spoilers), e.g. 'رسميًا… التريلر وصل!' or 'عودة منتظرة أخيرًا'.",
  "post_text": "Crisp Arabic post (40 to 80 words): 1 short hook sentence, then 2 to 4 bullet points with '• ' for confirmed facts ONLY (release date, studio, platform, cast, theme song), separated by blank lines (\\n\\n), ending with 1 short Arabic engagement question. No URLs, no hashtags."
}}

STRICT RULES:
1. should_publish = true ONLY for official trailers / teasers / PVs / announcement trailers of an anime series, season, or film.
2. should_publish = false for: episodes, clips, openings/endings, reactions, reviews, recaps, interviews, event streams, merchandise, game-only or non-anime content, dubs, or an exact re-upload of the SAME trailer already listed below.
3. hype_score (integer 1 to 10): 9-10 = massive global franchise/sequel/film; 6-8 = popular seasonal anime or well-known studio; 4-5 = mid/standard anime; 1-3 = very obscure/minor project. popularity_score mirrors how many Arabic fans know and love this title. A trailer for a beloved franchise always outranks an obscure one.
4. Only state facts present in the title/description below. NEVER invent dates, studios, cast, or plot. Omit missing details silently.
5. Write "title_ar" and "post_text" in Arabic.
{ARABIC_TERMS_GLOSSARY}

Recently published trailers:
{recent}

Video:
Channel: {meta.get('channel') or meta.get('uploader') or ''}
Views so far: {meta.get('view_count') or 'unknown'}
Title: {meta.get('title', '')}
Description: {description}
"""
    return extract_json(llm(prompt, max_tokens=1500))


# ============================== Subtitles ==============================
_TIME_RE = re.compile(r"(\d+):(\d+):(\d+)[,.](\d+)\s*-->\s*(\d+):(\d+):(\d+)[,.](\d+)")


def _to_sec(h, m, s, ms):
    return int(h) * 3600 + int(m) * 60 + int(s) + int(ms.ljust(3, "0")[:3]) / 1000.0


def _fmt_ts(sec):
    ms = int(round(sec * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def parse_srt(text):
    cues = []
    for block in re.split(r"\n\s*\n", text.replace("\r\n", "\n").strip()):
        lines = block.split("\n")
        for i, line in enumerate(lines):
            m = _TIME_RE.search(line)
            if m:
                g = m.groups()
                body = " ".join(l.strip() for l in lines[i + 1:] if l.strip())
                body = html.unescape(re.sub(r"<[^>]+>|\{\\[^}]*\}", "", body)).strip()
                if body:
                    cues.append({"start": _to_sec(*g[:4]), "end": _to_sec(*g[4:]), "text": body})
                break
    return cues


def write_srt(cues, path):
    with open(path, "w", encoding="utf-8") as f:
        for i, c in enumerate(cues, 1):
            f.write(f"{i}\n{_fmt_ts(c['start'])} --> {_fmt_ts(c['end'])}\n{c['text']}\n\n")


def _translate_batch(texts):
    prompt = (
        "Translate these English anime-trailer subtitle lines into natural, concise Modern Standard Arabic. "
        "trailer=إعلان ترويجي (never مقطورة), teaser=إعلان تشويقي, season=موسم, arc=أرك. "
        "Keep proper names (anime titles, characters) in Latin letters. Keep each line short. "
        "Return ONLY a JSON array of strings with EXACTLY "
        f"{len(texts)} items, in the same order, no commentary.\n\n"
        + json.dumps(texts, ensure_ascii=False)
    )
    try:
        out = extract_json(llm(prompt, max_tokens=3000), "[")
        if isinstance(out, list) and len(out) == len(texts) and all(isinstance(x, str) for x in out):
            return [fix_arabic_terms(x.strip()) for x in out]
    except Exception as e:
        logger.warning(f"Subtitle batch translation failed: {e}")
    if len(texts) == 1:
        raise TransientError("subtitle translation failed")
    mid = len(texts) // 2
    return _translate_batch(texts[:mid]) + _translate_batch(texts[mid:])


def translate_cues(cues, batch=40):
    out = []
    for i in range(0, len(cues), batch):
        chunk = cues[i:i + batch]
        arabic = _translate_batch([c["text"] for c in chunk])
        out += [{"start": c["start"], "end": c["end"], "text": t} for c, t in zip(chunk, arabic) if t]
    return out


def prepare_subtitles(item, workdir):
    mode = item.get("sub_mode", "none")
    if mode == "none":
        return None, None
    found = glob.glob(os.path.join(workdir, "src.*.vtt")) + glob.glob(os.path.join(workdir, "src.*.srt"))
    if not found:
        return None, None
    try:
        raw = os.path.join(workdir, "raw_subs.srt")
        run_cmd(["ffmpeg", "-y", "-loglevel", "error", "-i", found[0], raw], workdir)
        with open(raw, "r", encoding="utf-8", errors="ignore") as f:
            cues = parse_srt(f.read())
        if not cues:
            return None, None
        if mode == "translate_en":
            cues = translate_cues(cues)
            tag = "translated"
        else:
            tag = "official_ar"
        write_srt(cues, os.path.join(workdir, "subs.srt"))
        return "subs.srt", tag
    except Exception as e:
        logger.warning(f"Subtitles skipped: {e}")
        return None, None


# ============================== Media (ffmpeg) ==============================
def run_cmd(cmd, cwd=None, timeout=900):
    p = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        tail = (p.stderr or "")[-600:]
        raise TransientError(f"{cmd[0]} failed: {tail}")
    return p.stdout


def probe(path):
    out = run_cmd([
        "ffprobe", "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=width,height:format=duration", "-of", "json", path,
    ])
    info = json.loads(out)
    s = (info.get("streams") or [{}])[0]
    return int(s.get("width", 0)), int(s.get("height", 0)), float(info.get("format", {}).get("duration", 0))


def _sub_filter(srt):
    return f",subtitles={srt}:force_style='{SUB_STYLE}'" if srt else ""


def _find_arabic_font():
    candidates = [
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
        "/usr/share/fonts/opentype/noto/NotoSansArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def encode_tg(workdir, src, srt, crf=20, max_h=1080):
    """Telegram version: original framing, best quality under the size cap."""
    out = "tg.mp4"
    vf = f"scale=-2:'min({max_h},trunc(ih/2)*2)':flags=lanczos{_sub_filter(srt)},setsar=1"
    run_cmd([
        "ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vf", vf,
        "-c:v", "libx264", "-preset", "medium", "-profile:v", "high",
        "-crf", str(crf), "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", out,
    ], workdir)
    return os.path.join(workdir, out)


def _make_reel_overlay(workdir, kind, title_ar, hook_ar="", subs_used=True):
    """Transparent 1080x1920 overlay: badge + title in the top black band,
    AniScoop branding in the bottom black band. Nothing covers the video."""
    from PIL import Image, ImageDraw, ImageFont
    base = os.path.dirname(os.path.abspath(__file__))
    def font(size, weight="ExtraBold"):
        for name in (f"Alexandria-{weight}.ttf", "Alexandria-Bold.ttf"):
            path = os.path.join(base, "assets", "fonts", name)
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
        for fallback in ("/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
                         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
            if os.path.exists(fallback):
                return ImageFont.truetype(fallback, size)
        return ImageFont.load_default(size=size)

    img = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    accent = (225, 29, 72, 255)

    # Kind badge, centred in the top band.
    badge_font = font(40, "Bold")
    badge_text = (kind or "إعلان ترويجي").strip()
    bw = int(draw.textlength(badge_text, font=badge_font,
                             direction="rtl", language="ar")) + 72
    draw.rounded_rectangle([(1080 - bw) // 2, 84, (1080 + bw) // 2, 164],
                           radius=40, fill=accent)
    draw.text((540, 126), badge_text, font=badge_font, fill=(255, 255, 255, 255),
              anchor="mm", direction="rtl", language="ar")

    # Hook: the first thing a scroller reads, big and honest.
    hook = fix_arabic_terms(re.sub(r"\s+", " ", (hook_ar or "")).strip())
    title_y = 196
    if hook:
        hook_size = 66
        while hook_size > 38 and draw.textlength(
                hook, font=font(hook_size), direction="rtl",
                language="ar") > 960:
            hook_size -= 4
        draw.text((540, 188), hook, font=font(hook_size), fill=(255, 255, 255, 255),
                  anchor="ma", direction="rtl", language="ar",
                  stroke_width=2, stroke_fill=(0, 0, 0, 180))
        title_y = 300

    # Title, wrapped and centred under the badge (still in the black
    # band).  Shared wrap_text: the old local copy glued a whole
    # Latin title into one unit wider than the 1080px frame.
    title = fix_arabic_terms(re.sub(r"\s+", " ", (title_ar or "")).strip())
    lines, title_font, size = [], font(40), 40
    for size in (58, 52, 46, 40):
        title_font = font(size)
        if len(wrap_text(draw, title, title_font, 920, 99)) <= 3 or size == 40:
            lines = wrap_text(draw, title, title_font, 920, 3)
            break
    y = title_y
    for line in lines[:3]:
        draw.text((540, y), line, font=title_font, fill=(255, 255, 255, 255),
                  anchor="ma", direction="rtl", language="ar",
                  stroke_width=2, stroke_fill=(0, 0, 0, 180))
        y += int(size * 1.35)

    # Bottom band: Telegram CTA pill, then transparent logo + tagline.
    cta_font = font(40, "Bold")
    cta_text = ("التريلر الكامل مترجم في Telegram" if subs_used
                else "التريلر الكامل في Telegram")
    cw = int(draw.textlength(cta_text, font=cta_font,
                             direction="rtl", language="ar")) + 76
    cta_y = 1920 - 104 - 150 - 96
    draw.rounded_rectangle([(1080 - cw) // 2, cta_y, (1080 + cw) // 2, cta_y + 76],
                           radius=38, fill=accent)
    draw.text((540, cta_y + 38), cta_text, font=cta_font,
              fill=(255, 255, 255, 255), anchor="mm",
              direction="rtl", language="ar")

    # Bottom band: transparent logo + tagline.
    logo_path = os.path.join(base, "assets", "pictures", "aniscoop_noB.png")
    chip_h, chip_y = 104, 1920 - 104 - 150
    try:
        logo = Image.open(logo_path).convert("RGBA")
        bbox = logo.getchannel("A").getbbox()
        if bbox:
            logo = logo.crop(bbox)
        inner_h = chip_h
        inner_w = int(inner_h * logo.width / logo.height)
        resized = logo.resize((inner_w, inner_h), Image.LANCZOS)
        # Transparent logo as-is, no white capsule; soft shadow only.
        shadow = Image.new("RGBA", resized.size, (0, 0, 0, 0))
        shadow.putalpha(resized.getchannel("A").point(lambda a: a * 90 // 255))
        img.paste(shadow, ((1080 - inner_w) // 2 + 3, chip_y + 4), shadow)
        img.paste(resized, ((1080 - inner_w) // 2, chip_y), resized)
    except Exception:
        draw.text((540, chip_y + chip_h // 2), "AniScoop", font=font(52),
                  fill=(225, 29, 72, 255), anchor="mm")
    draw.text((540, 1920 - 118), "أخبار الأنمي بالعربية • AniScoop",
              font=font(38, "Bold"), fill=(203, 213, 225, 255), anchor="ma",
              direction="rtl", language="ar")
    path = os.path.join(workdir, "reel_overlay.png")
    img.save(path)
    return path


def _has_audio_stream(workdir, src):
    try:
        out = run_cmd(["ffprobe", "-v", "error", "-select_streams", "a",
                       "-show_entries", "stream=index", "-of", "csv=p=0", src],
                      workdir)
        return bool(out.strip())
    except Exception:
        return True


def _make_reel_end_overlay(workdir, cta_y, subs_used=True):
    """Transparent overlay shown only in the last seconds of the Reel:
    a clear Telegram invitation in the black band, never over the scene."""
    from PIL import Image, ImageDraw, ImageFont
    base = os.path.dirname(os.path.abspath(__file__))
    def font(size, weight="ExtraBold"):
        for name in (f"Alexandria-{weight}.ttf", "Alexandria-Bold.ttf"):
            path = os.path.join(base, "assets", "fonts", name)
            if os.path.exists(path):
                return ImageFont.truetype(path, size)
        for fallback in ("/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
                         "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"):
            if os.path.exists(fallback):
                return ImageFont.truetype(fallback, size)
        return ImageFont.load_default(size=size)
    img = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    accent = (225, 29, 72, 255)
    draw.rounded_rectangle([90, cta_y, 990, cta_y + 210], radius=44,
                           fill=(10, 12, 18, 235), outline=accent, width=4)
    draw.text((540, cta_y + 62), "التريلر الكامل مترجم" if subs_used else "التريلر الكامل", font=font(54),
              fill=(255, 255, 255, 255), anchor="mm",
              direction="rtl", language="ar")
    draw.text((540, cta_y + 148), "في Telegram — الرابط في البايو",
              font=font(42, "Bold"), fill=(203, 213, 225, 255), anchor="mm",
              direction="rtl", language="ar")
    path = os.path.join(workdir, "reel_end_overlay.png")
    img.save(path)
    return path


def reel_segment(duration):
    """Instagram gets a tight cut when the trailer is long; Telegram
    always keeps the full trailer. Returns (start, seconds)."""
    if duration <= 75:
        return 0.0, float(duration)
    return min(15.0, duration - 60.0), 60.0


def default_hook(item):
    hook = (item.get("hook_ar") or "").strip()
    if hook:
        return hook
    return {"تريلر رسمي": "رسميًا… التريلر وصل!",
            "عرض تشويقي": "أول نظرة رسمية!",
            "إعلان ترويجي": "إعلان جديد وصل!",
            "إعلان رسمي": "رسميًا… إعلان جديد!"}.get(
                item.get("kind", ""), "رسميًا… التريلر وصل!")


def _shift_srt(workdir, srt, start, seconds):
    """Subtitle file for the Reel cut, shifted to the segment start."""
    if not srt:
        return None
    try:
        with open(os.path.join(workdir, srt), encoding="utf-8",
                  errors="ignore") as f:
            cues = parse_srt(f.read())
        shifted = [{"start": max(0.0, c["start"] - start),
                    "end": max(0.1, c["end"] - start), "text": c["text"]}
                   for c in cues
                   if c["end"] > start and c["start"] < start + seconds]
        if not shifted:
            return None
        write_srt(shifted, os.path.join(workdir, "ig_subs.srt"))
        return "ig_subs.srt"
    except Exception as e:
        # Wrong-timing subtitles are worse than none.
        logger.warning(f"Reel subtitle shift failed: {e}")
        return None


def encode_ig(workdir, src, srt, vertical=True, crf=20, pad_black=True,
              out="ig.mp4", header_text="", kind="", title_ar="",
              hook_ar="", start=0.0, clip_seconds=None):
    """Instagram Reel: 1080x1920, black bands, descriptive text in the bands
    (never over the video), Arabic subtitles burned on the video itself,
    H.264 High/yuv420p/30fps/AAC 48kHz/faststart per Meta's spec."""
    if not title_ar and header_text:
        parts = header_text.split("—", 1)
        kind = kind or parts[0].strip()
        title_ar = parts[1].strip() if len(parts) > 1 else header_text
    overlay = _make_reel_overlay(workdir, kind, title_ar, hook_ar=hook_ar, subs_used=bool(srt))
    src_w, src_h, src_dur = probe(os.path.join(workdir, src))
    clip = float(clip_seconds or max(0.0, src_dur - start))
    fitted_h = min(1400.0, 1080.0 * src_h / src_w) if src_w else 608.0
    video_bottom = (1920 - fitted_h) / 2 + fitted_h
    cta_y = int(min(1920 - 250, video_bottom + 70))
    end_overlay = _make_reel_end_overlay(workdir, cta_y, subs_used=bool(srt))
    end_from = max(0.0, clip - 2.5)
    # Fit the video between the header/footer bands (max height 1400),
    # burn subtitles on the video, pad to 9:16 black, then overlay text.
    fc = (
        "[0:v]scale=1080:1400:force_original_aspect_ratio=decrease"
        ":force_divisible_by=2:flags=lanczos"
        f"{_sub_filter(srt)},"
        "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black,"
        "fps=30,setsar=1[bg];[bg][1:v]overlay=0:0[bg2];"
        f"[bg2][2:v]overlay=0:0:enable='gte(t\\,{end_from:.2f})',"
        "format=yuv420p[v]"
    )
    cmd = ["ffmpeg", "-y", "-loglevel", "error",
           "-ss", f"{start:.2f}", "-i", src, "-i", overlay, "-i", end_overlay]
    if _has_audio_stream(workdir, src):
        cmd += ["-filter_complex", fc, "-map", "[v]", "-map", "0:a:0"]
    else:  # Instagram rejects silent reels; add a silent AAC track.
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                "-filter_complex", fc, "-map", "[v]", "-map", "3:a", "-shortest"]
    cmd += [
        "-c:v", "libx264", "-preset", "medium", "-profile:v", "high",
        "-level", "4.1", "-crf", str(crf), "-maxrate", "12M", "-bufsize", "24M",
        "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
        "-pix_fmt", "yuv420p", "-r", "30",
        "-c:a", "aac", "-b:a", "160k", "-ar", "48000", "-ac", "2",
        "-movflags", "+faststart", "-t", f"{clip:.2f}", out,
    ]
    run_cmd(cmd, workdir)
    return os.path.join(workdir, out)


def check_frames_safe(workdir, src, duration, points=(0.03, 0.2, 0.4, 0.6, 0.8, 0.97)):
    for i, p in enumerate(points):
        name = f"frame_{i}.jpg"
        run_cmd([
            "ffmpeg", "-y", "-loglevel", "error", "-ss", f"{duration * p:.2f}", "-i", src,
            "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", name,
        ], workdir)
        with open(os.path.join(workdir, name), "rb") as f:
            verdict = vision_is_safe(f.read())
        if verdict is None:
            raise TransientError("vision check unavailable")
        if not verdict:
            raise UnsafeVideo(f"frame {i} rejected")


@dataclass
class Media:
    tg_path: Optional[str] = None
    ig_path: Optional[str] = None
    src_name: Optional[str] = None
    srt_name: Optional[str] = None
    width: int = 0
    height: int = 0
    duration: float = 0.0
    subs_used: Optional[str] = None
    extra: dict = field(default_factory=dict)


def prepare_media(item, workdir, need_tg, need_ig, pad_black=False):
    from yt_dlp import YoutubeDL
    sub_lang = item.get("sub_lang") if item.get("sub_mode") != "none" else None
    opts = ydl_base_opts()
    opts.update({
        "format": "bv*[height<=1080]+ba/b[height<=1080]/b",
        "outtmpl": os.path.join(workdir, "src.%(ext)s"),
        "merge_output_format": "mp4",
        "writesubtitles": bool(sub_lang),
        "subtitleslangs": [sub_lang] if sub_lang else [],
        "subtitlesformat": "vtt/srt/best",
    })
    try:
        with YoutubeDL(opts) as ydl:
            ydl.download([item["link"]])
    except Exception as e:
        if _is_bot_block(e):
            raise YouTubeBlocked(str(e))
        raise TransientError(f"download failed: {e}")

    videos = [p for p in glob.glob(os.path.join(workdir, "src.*"))
              if p.rsplit(".", 1)[-1].lower() in ("mp4", "mkv", "webm", "mov")]
    if not videos:
        raise TransientError("downloaded file not found")
    src = os.path.basename(videos[0])

    w, h, dur = probe(os.path.join(workdir, src))
    if dur < MIN_VIDEO_SECONDS or dur > MAX_VIDEO_SECONDS + 5:
        raise BadDuration(f"unexpected duration {dur:.0f}s")

    check_frames_safe(workdir, src, dur)

    srt, used = prepare_subtitles(item, workdir)
    media = Media(width=w, height=h, duration=dur, subs_used=used, src_name=src, srt_name=srt)

    if need_tg:
        crf, max_h = 20, 1080
        for _ in range(4):
            media.tg_path = encode_tg(workdir, src, srt, crf=crf, max_h=max_h)
            if os.path.getsize(media.tg_path) <= TG_MAX_BYTES:
                break
            crf, max_h = crf + 3, max(540, max_h - 180)
        else:
            raise TransientError("video still above Telegram size limit")
        media.width, media.height, media.duration = probe(media.tg_path)

    if need_ig:
        start, clip = reel_segment(dur)
        media.extra["reel_start"] = start
        media.extra["reel_seconds"] = clip
        media.ig_path = encode_ig(
            workdir, src, _shift_srt(workdir, srt, start, clip),
            vertical=IG_VERTICAL, pad_black=True,
            kind=item.get("kind", "إعلان ترويجي"),
            title_ar=item.get("title_ar", ""),
            hook_ar=default_hook(item), start=start, clip_seconds=clip,
        )
        if os.path.getsize(media.ig_path) > IG_MAX_BYTES:
            raise TransientError("reel file above Instagram size limit")
    return media


# ============================== Captions ==============================
def sub_note(used):
    return {"official_ar": "🌐 مترجم إلى العربية", "translated": "🌐 ترجمة عربية آلية"}.get(used, "")


def tg_message_link(message_id):
    if not message_id:
        return None
    if TELEGRAM_CHANNEL_USERNAME:
        return f"https://t.me/{TELEGRAM_CHANNEL_USERNAME.lstrip('@')}/{message_id}"
    cid = str(TELEGRAM_CHANNEL_ID or "")
    if cid.startswith("@"):
        return f"https://t.me/{cid[1:]}/{message_id}"
    if cid.startswith("-100"):
        return f"https://t.me/c/{cid[4:]}/{message_id}"
    return None


def _strip_hashtags(text):
    out = re.sub(r"#[^\s#]+", "", text or "")
    out = re.sub(r"https?://\S+|www\.\S+", "", out)
    out = re.sub(r"@[A-Za-z0-9_.]+", "", out)
    return fix_arabic_terms(out).strip()


def build_tg_caption(item, used):
    note = sub_note(used)
    clean_title = _clean_title_ar(item.get("title_ar", ""), item.get("kind", ""))
    kind = item.get("kind", "إعلان ترويجي")
    parts = [f"🎬 <b>{html.escape(clean_title)}</b>",
             f"<i>{html.escape(kind)}</i>",
             html.escape(_strip_hashtags(item["post_body"]))]
    if item.get("source"):
        parts.append(f"📺 المصدر: {html.escape(item['source'])}")
    if note:
        parts.append(note)
    return "\n\n".join(parts)


def build_ig_reel_caption(item, used, tg_link):
    note = sub_note(used)
    clean_title = _clean_title_ar(item.get("title_ar", ""), item.get("kind", ""))
    parts = [f"🎬 {clean_title}", _strip_hashtags(item["post_body"])]
    if note:
        parts.append(note)
    translated = " مترجم" if used else ""
    if tg_link:
        parts.append(f"📺 التريلر الكامل{translated} في Telegram، "
                     f"مع جدول الحلقات والبوسترات:\n{tg_link}")
    else:
        parts.append(f"📺 التريلر الكامل{translated} في Telegram — الرابط في البايو")
    return "\n\n".join(parts)[:2200]


def build_ig_announce_caption(item, tg_link):
    link_line = f"\n{tg_link}" if tg_link else "\nالرابط في البايو"
    clean_title = _clean_title_ar(item.get("title_ar", ""), item.get("kind", ""))
    parts = [
        f"🎬 {clean_title}",
        _strip_hashtags(item["post_body"]),
        f"📺 الفيديو متوفر الآن على قناتنا في تيليغرام 👇{link_line}",
    ]
    return "\n\n".join(parts)[:2200]


# ============================== Telegram ==============================
async def tg_send_video(item, media, caption_html):
    from telegram import Bot
    from telegram.request import HTTPXRequest
    bot = Bot(token=TELEGRAM_BOT_TOKEN, request=HTTPXRequest(connect_timeout=30, read_timeout=180, write_timeout=180, pool_timeout=30))
    short = len(caption_html) <= 1024
    title_only = caption_html.split("\n\n")[0]
    with open(media.tg_path, "rb") as f:
        msg = await bot.send_video(
            chat_id=TELEGRAM_CHANNEL_ID,
            video=f,
            caption=caption_html if short else title_only,
            parse_mode="HTML",
            supports_streaming=True,
            width=media.width or None,
            height=media.height or None,
            duration=int(media.duration),
            read_timeout=600, write_timeout=600, connect_timeout=30, pool_timeout=30,
        )
    if not short:
        try:
            await bot.send_message(chat_id=TELEGRAM_CHANNEL_ID, text=caption_html[:4096], parse_mode="HTML")
        except Exception as e:
            # Video already landed; a caption failure must never
            # cause the video to be sent again.
            logger.warning(f"Telegram caption follow-up failed: {e}")
    return msg.message_id


# ============================== Instagram ==============================
def _ig_base():
    return f"https://graph.facebook.com/{IG_API_VERSION}"


def _ig_wait_finished(container_id, timeout=600, interval=10):
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        try:
            last = requests.get(
                f"{_ig_base()}/{container_id}",
                params={"fields": "status_code,status", "access_token": IG_ACCESS_TOKEN},
                timeout=30,
            ).json()
        except Exception as e:
            last = {"error": str(e)}
        code = last.get("status_code")
        if code in ("FINISHED", "PUBLISHED"):
            return True, last
        if code in ("ERROR", "EXPIRED"):
            return False, last
        time.sleep(interval)
    return False, {"timeout": True, **last}


def _ig_result_is_uncertain(info) -> bool:
    """True when Instagram may already have the Reel but told us it failed.

    Haikyu proved this is real: ProcessingFailedError came back, yet the
    Reel was live. After a container exists, any processing/publish error,
    timeout, or dropped response is ambiguous, so the same Reel must never
    be submitted again automatically.
    """
    if not isinstance(info, dict):
        return False
    if info.get("uncertain"):
        return True
    stage = str(info.get("stage") or "")
    if stage in ("processing", "processing_url", "publish", "publish_url",
                 "upload"):
        return True
    blob = json.dumps(info, ensure_ascii=False, default=str).lower()
    return any(marker in blob for marker in (
        "processingfailederror", "processing failed", "timeout",
        "timed out", "connection", "read timed out"))


def _ig_recent_media_has(caption: str) -> bool | None:
    """Check recent IG media for this caption. True=found, False=not found,
    None=could not verify (caller must stay uncertain, never re-post)."""
    if not (IG_USER_ID and IG_ACCESS_TOKEN):
        return None
    marker = " ".join((caption or "").split())[:80].lower()
    if not marker:
        return None
    try:
        r = requests.get(
            f"{_ig_base()}/{IG_USER_ID}/media",
            params={"fields": "id,caption,media_type,timestamp",
                    "limit": 10, "access_token": IG_ACCESS_TOKEN},
            timeout=30)
        data = r.json()
        if "data" not in data:
            return None
        for media in data.get("data") or []:
            existing = " ".join(str(media.get("caption") or "").split()).lower()
            if marker and marker in existing:
                return True
        return False
    except Exception as e:
        logger.warning(f"IG recent-media verification failed: {e}")
        return None


def _ig_uncertain_result(stage, response, caption, container_id=None):
    """Resolve an ambiguous Reel result: verify recent media; if the Reel
    is there, report success; otherwise mark uncertain so no retry ever
    submits the same Reel a second time."""
    found = _ig_recent_media_has(caption)
    info = {"stage": stage, "response": response,
            "container_id": container_id}
    if found:
        logger.info("Reel found in recent IG media despite error response; "
                    "treating as published, no retry.")
        return True, {**info, "verified_recent_media": True}
    logger.warning("Reel result uncertain (may already be live); "
                   "automatic retry disabled for this item.")
    return False, {**info, "uncertain": True,
                   "verified_recent_media": found}


def _ig_publish_container(container_id):
    r = requests.post(
        f"{_ig_base()}/{IG_USER_ID}/media_publish",
        data={"creation_id": container_id, "access_token": IG_ACCESS_TOKEN},
        timeout=60,
    ).json()
    return ("id" in r), r


def _probe_video_specs(path):
    try:
        out = run_cmd([
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,pix_fmt,width,height,r_frame_rate"
            ":format=duration", "-of", "json", path])
        info = json.loads(out)
        stream = (info.get("streams") or [{}])[0]
        stream["duration"] = float(info.get("format", {}).get("duration", 0))
        return stream
    except Exception as e:
        logger.warning(f"ffprobe specs failed: {e}")
        return {}


def _host_reel_temp(path):
    """Host the Reel MP4 on a temporary public host OUTSIDE the repo so
    Meta can fetch it via video_url and process it asynchronously.
    The resumable rupload path processes inside the upload request and
    gives up after ~35s, which kills longer (60s+) Reels with
    ProcessingFailedError even when the file is valid."""
    name = os.path.basename(path)
    hosts = []  # sequential: stop at first fetchable host
    # tmpfiles first: it is the host that actually works from Actions.
    try:
        with open(path, "rb") as fh:
            r = requests.post(
                "https://tmpfiles.org/api/v1/upload",
                data={"expire": "21600"},
                files={"file": (name, fh, "video/mp4")},
                timeout=300, headers={"User-Agent": "AniScoop/1.0"})
        page = ((r.json() or {}).get("data") or {}).get("url", "")
        if page:
            page = page.replace("http://", "https://", 1)
            direct = None
            try:
                html_page = requests.get(page, timeout=30).text
                m = re.search(r"https://tmpfiles\.org/dl/[^\"\'<> ]+", html_page)
                if m:
                    direct = m.group(0)
            except Exception:
                pass
            hosts.append(("tmpfiles", direct or page.replace(
                "tmpfiles.org/", "tmpfiles.org/dl/", 1)))
    except Exception as e:
        logger.warning(f"Reel tmpfiles hosting failed: {e}")
    def _fetchable(url):
        try:
            head = requests.head(url, timeout=30, allow_redirects=True)
            ctype = head.headers.get("Content-Type", "")
            return head.status_code == 200 and (
                "video" in ctype or "octet-stream" in ctype)
        except Exception:
            return False
    for label, url in hosts:
        if _fetchable(url):
            logger.info(f"Reel hosted temporarily on {label} for video_url.")
            return url
    hosts = []
    for label, endpoint, extra in (
            ("litterbox",
             "https://litterbox.catbox.moe/resources/internals/api.php",
             {"time": "72h"}),):  # no permanent catbox copy
        try:
            with open(path, "rb") as fh:
                r = requests.post(
                    endpoint, data={"reqtype": "fileupload", **extra},
                    files={"fileToUpload": (name, fh, "video/mp4")},
                    timeout=300, headers={"User-Agent": "AniScoop/1.0"})
            url = (r.text or "").strip()
            if r.status_code == 200 and url.startswith("https://"):
                hosts.append((label, url))
            else:
                logger.warning(f"Reel {label} hosting failed: {url[:120]}")
        except Exception as e:
            logger.warning(f"Reel {label} hosting failed: {e}")
    for label, url in hosts:
        if _fetchable(url):
            logger.info(f"Reel hosted temporarily on {label} for video_url.")
            return url
        logger.warning(f"Reel host {label} not fetchable as video.")
    return None


def _ig_publish_reel_url(video_url, caption, cover_url=None):
    """Reels container from a public video_url: Meta downloads and
    processes asynchronously, so long Reels are not cut off."""
    data = {"media_type": "REELS", "video_url": video_url,
            "caption": caption[:2200], "access_token": IG_ACCESS_TOKEN}
    if cover_url:
        data["cover_url"] = cover_url
    else:
        data["thumb_offset"] = "1000"
    try:
        r1 = requests.post(f"{_ig_base()}/{IG_USER_ID}/media", data=data,
                           timeout=60).json()
    except Exception as e:
        return _ig_uncertain_result("create_container_url", str(e),
                                    caption, None)
    cid = r1.get("id")
    if not cid:
        return False, {"stage": "create_container_url", "response": r1}
    ok, status = _ig_wait_finished(cid)
    if not ok:
        return _ig_uncertain_result("processing_url", status, caption, cid)
    try:
        ok, res = _ig_publish_container(cid)
    except Exception as e:
        return _ig_uncertain_result("publish_url", str(e), caption, cid)
    if ok:
        return True, {"stage": "publish_url", "response": res,
                      "container_id": cid}
    return _ig_uncertain_result("publish_url", res, caption, cid)


def ig_publish_reel(path, caption, cover_url=None):
    """Publish a Reel. Primary path: temporary hosting + video_url
    (async processing, safe for long Reels). Fallback: resumable
    rupload. NOTE: share_to_feed is NOT sent on the resumable flow."""
    specs = _probe_video_specs(path)
    logger.info(f"Reel specs: {specs}")
    if specs.get("duration", 99) < 3:
        return False, {"stage": "validate", "response": "video shorter than 3s"}
    hosted = _host_reel_temp(path)
    if hosted:
        try:
            ok, info = _ig_publish_reel_url(hosted, caption, cover_url)
            if ok:
                return True, info
            if _ig_result_is_uncertain(info):
                # Meta may already have this Reel; a resumable fallback
                # could publish the same Reel twice. Stop here.
                return False, info
            logger.warning(f"Reel video_url path failed, falling back "
                           f"to resumable: {info}")
        except Exception as e:
            # Container may exist at Meta: never fall back blindly.
            return False, {"stage": "video_url_exception",
                           "response": str(e), "uncertain": True}
    last = None
    for attempt in range(1, 3):
        cid = None
        try:
            data = {"media_type": "REELS", "upload_type": "resumable",
                    "caption": caption[:2200], "access_token": IG_ACCESS_TOKEN}
            if cover_url:
                data["cover_url"] = cover_url
            else:
                data["thumb_offset"] = "1000"
            r1 = requests.post(f"{_ig_base()}/{IG_USER_ID}/media", data=data,
                               timeout=60).json()
            cid = r1.get("id")
            if not cid:
                last = {"stage": "create_container", "response": r1}
                logger.warning(f"Reel container failed (attempt {attempt}): {r1}")
                time.sleep(5)
                continue
            uri = r1.get("uri") or \
                f"https://rupload.facebook.com/ig-api-upload/{IG_API_VERSION}/{cid}"
            size = os.path.getsize(path)
            with open(path, "rb") as f:
                up = requests.post(
                    uri,
                    headers={"Authorization": f"OAuth {IG_ACCESS_TOKEN}",
                             "offset": "0", "file_size": str(size),
                             "Content-Type": "application/octet-stream",
                             "Content-Length": str(size)},
                    data=f, timeout=900)
            try:
                up_json = up.json()
            except ValueError:
                up_json = {"http_status": up.status_code, "body": up.text[:300]}
            if up.status_code >= 400 or "error" in up_json \
                    or not up_json.get("success", True):
                # Container exists and bytes may have landed: ambiguous.
                return _ig_uncertain_result("upload", up_json, caption, cid)
            ok, status = _ig_wait_finished(cid)
            if not ok:
                # ProcessingFailedError can still mean the Reel went live
                # (Haikyu). Verify recent media; never resubmit blindly.
                return _ig_uncertain_result(
                    "processing", status, caption, cid)
            ok, res = _ig_publish_container(cid)
            if ok:
                return True, {"stage": "publish", "response": res,
                              "container_id": cid}
            return _ig_uncertain_result("publish", res, caption, cid)
        except Exception as e:
            if cid:
                return _ig_uncertain_result(
                    "exception", str(e), caption, cid)
            last = {"stage": "exception", "response": str(e)}
            logger.warning(f"Reel publish exception (attempt {attempt}): {e}")
            time.sleep(5)
    return False, last


def ig_publish_image(image_url, caption):
    try:
        r1 = requests.post(
            f"{_ig_base()}/{IG_USER_ID}/media",
            data={"image_url": image_url, "caption": caption, "access_token": IG_ACCESS_TOKEN},
            timeout=60,
        ).json()
        cid = r1.get("id")
        if not cid:
            return False, {"stage": "create_container", "response": r1}
        ok, status = _ig_wait_finished(cid, timeout=90, interval=5)
        if not ok:
            return False, {"stage": "processing", "response": status}
        ok, res = _ig_publish_container(cid)
        return ok, {"stage": "publish", "response": res}
    except Exception as e:
        return False, {"stage": "exception", "response": str(e)}


def decide_ig_mode(item):
    if not (IG_USER_ID and IG_ACCESS_TOKEN):
        return "off"
    if IG_MODE in ("off", "announce"):
        return IG_MODE
    if item.get("duration", 0) > IG_REEL_MAX_SECONDS:
        return "announce"
    return "reel"


_TRAILER_KIND_PATTERNS = (
    ("teaser", re.compile(r"\bteaser\b|ティザー", re.I)),
    ("pv", re.compile(r"\bpv\b|本\s*pv|第\d+弾\s*pv", re.I)),
    ("trailer", re.compile(r"\btrailer\b|予告|特報", re.I)),
)
_TRAILER_DEDUPE_WINDOW_DAYS = 7


def _trailer_title_key(title: str) -> str:
    """Normalised trailer identity across channels/re-uploads.

    The announcement kind (teaser / trailer / PV) and the season
    number are part of the identity: a teaser and the later official
    trailer are different announcements, and so are trailers for
    different seasons.  The old key deleted both, so the official
    trailer after a teaser was skipped as a "duplicate" forever.
    """
    raw = (title or "").lower()
    kind, kind_pos = "", None
    for name, pattern in _TRAILER_KIND_PATTERNS:
        m = pattern.search(raw)
        if m and (kind_pos is None or m.start() < kind_pos):
            kind, kind_pos = name, m.start()
    season = ""
    m = (re.search(r"\bseason\s*(\d+)\b", raw)
         or re.search(r"\b(\d+)(?:st|nd|rd|th)\s+season\b", raw)
         or re.search(r"第(\d+)期", raw))
    if m:
        season = f"season{m.group(1)}"
    elif re.search(r"\bfinal\s+season\b", raw):
        season = "seasonfinal"
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", raw)
    text = re.sub(r"\b(?:season\s*\d+|\d+(?:st|nd|rd|th)\s+season|"
                  r"final\s+season)\b", " ", text)
    text = re.sub(r"\b(official|trailer|teaser|pv|video|anime|"
                  r"crunchyroll|netflix|aniplex|toho|kadokawa|mappa)\b",
                  " ", text)
    base = " ".join(re.findall(
        r"[a-z0-9]+|[\u3040-\u30ff\u4e00-\u9fff]+", text))
    return "|".join(part for part in (base, kind, season) if part)


def _recent_trailer_title_keys(history, queue, now=None):
    """Title keys that may block a new trailer.

    Only trailers actually published within the last few days, plus
    everything still queued.  Rejected/skipped history must never
    block a later announcement, and an old published trailer must
    not block a genuinely new one months later.
    """
    now = now or now_local()
    keys = set()
    for r in history:
        if r.get("status") != "نُشر" and not r.get("tg_published"):
            continue
        ts = parse_ts(r.get("published_at") or r.get("tg_published_at"))
        if not ts or (now - ts).total_seconds() > \
                _TRAILER_DEDUPE_WINDOW_DAYS * 86400:
            continue
        keys.add(_trailer_title_key(r.get("title_en", "")))
    for q in queue:
        keys.add(_trailer_title_key(q.get("title_en", "")))
    keys.discard("")
    return keys


# ============================== Collect ==============================
def collect_trailers():
    history, queue = load_history(), load_queue()
    known = {h.get("video_id") for h in history} | {q.get("video_id") for q in queue}
    # Cold start is decided once, before any rejection is recorded:
    # otherwise the first skipped video flips the age limit from
    # 3 to 14 days and old trailers flood a fresh state.
    cold_start = not known
    # Same trailer re-uploaded by another official channel: dedupe
    # on the normalised title as well as the video id.
    known_titles = _recent_trailer_title_keys(history, queue)
    added = 0

    for src in load_sources():
        if len(queue) >= QUEUE_MAX:
            break
        name = src.get("name") or src.get("handle") or src.get("channel_id")
        try:
            entries = list_channel_videos(src)
        except Exception as e:
            if _is_bot_block(e):
                logger.error("YouTube blocked this server (bot check). Add a YT_COOKIES secret.")
                _alert_admin("⚠️ AniScoop: YouTube حظر الخادم (فحص بوت) "
                             "أثناء جمع التريلرات؛ قد تحتاج الكوكيز تجديدًا.")
                break
            logger.warning(f"Source '{name}' failed: {e}")
            continue

        for e in reversed(entries):
            vid = e["id"]
            title = e.get("title") or ""
            if vid in known or len(queue) >= QUEUE_MAX:
                continue

            explicit = re.search(r"\b(trailer|teaser|pv)\b|予告|特報|本PV",
                                 title, re.I)
            if not TRAILER_RE.search(title) or (
                    EXCLUDE_RE.search(title) and not explicit):
                history.append({"video_id": vid, "title_en": title, "status": "تخطي - ليس إعلاناً"})
                known.add(vid)
                continue

            title_key = _trailer_title_key(title)
            if title_key and title_key in known_titles:
                history.append({"video_id": vid, "title_en": title,
                                "status": "تخطي - نفس الإعلان من قناة أخرى"})
                known.add(vid)
                continue
            try:
                meta = fetch_video_meta(vid)
            except YouTubeBlocked:
                save_history(history)
                return
            except Exception as ex:
                logger.warning(f"Metadata failed for {vid}: {ex}")
                continue

            live_status = meta.get("live_status")
            if live_status in ("is_live", "is_upcoming"):
                continue
            # was_live/post_live is usually a finished Premiere of a
            # real trailer: judge it by title/duration like any VOD.

            # Never publish an old trailer as if it were new. This also
            # protects the first run with empty state (cache cold start)
            # from re-posting trailers that already went out before.
            upload_date = str(meta.get("upload_date") or "")
            if len(upload_date) == 8 and upload_date.isdigit():
                try:
                    uploaded = datetime.strptime(upload_date, "%Y%m%d")
                    max_age_days = 3 if cold_start else 14
                    if (datetime.now() - uploaded).days > max_age_days:
                        history.append({"video_id": vid, "title_en": title,
                                        "status": "تخطي - فيديو قديم"})
                        known.add(vid)
                        continue
                except ValueError:
                    pass
            dur = meta.get("duration") or 0
            if dur < MIN_VIDEO_SECONDS or dur > MAX_VIDEO_SECONDS:
                history.append({"video_id": vid, "title_en": title, "status": "تخطي - مدة غير مناسبة"})
                known.add(vid)
                continue
            if (meta.get("age_limit") or 0) >= 18:
                history.append({"video_id": vid, "title_en": title, "status": "تخطي - مقيّد بالعمر"})
                known.add(vid)
                continue

            try:
                context = [h for h in history if h.get("status") == "نُشر"] + [
                    {"status": "في الطابور", "title_en": q.get("title_en", "")} for q in queue]
                ai = analyze_trailer(meta, context)
            except Exception as ex:
                logger.warning(f"Analysis failed for {vid}: {ex}")
                continue
            if ai.get("should_publish") is not True:
                history.append({"video_id": vid, "title_en": title, "status": "تخطي"})
                known.add(vid)
                save_history(history)
                continue

            thumb_url, thumb_bytes = best_thumbnail(vid)
            if not thumb_url:
                history.append({"video_id": vid, "title_en": title, "status": "تخطي - بلا صورة غلاف"})
                known.add(vid)
                continue
            verdict = vision_is_safe(thumb_bytes)
            if verdict is None:
                continue
            if not verdict:
                history.append({"video_id": vid, "title_en": title, "status": "تخطي - صورة غير آمنة"})
                known.add(vid)
                save_history(history)
                continue

            kind = ai.get("kind") if ai.get("kind") in (
                "تريلر رسمي", "عرض تشويقي", "إعلان ترويجي",
                "إعلان رسمي") else "إعلان ترويجي"
            title_ar = _clean_title_ar(ai.get("title_ar", title), kind)
            try:
                hype_score = max(1, min(10, int(ai.get("hype_score", 5))))
            except (TypeError, ValueError):
                hype_score = 5
            try:
                popularity_score = max(1, min(10, int(ai.get("popularity_score", 5))))
            except (TypeError, ValueError):
                popularity_score = 5
            if hype_score < 4 and popularity_score < 7:
                history.append({"video_id": vid, "title_en": title,
                                "status": f"تخطي - أولوية منخفضة ({hype_score})"})
                known.add(vid)
                save_history(history)
                continue

            sub_mode, sub_lang = pick_sub_track(meta)
            queue.append({
                "video_id": vid,
                "link": f"https://www.youtube.com/watch?v={vid}",
                "source": name,
                "title_en": title,
                "title_ar": title_ar,
                "kind": kind,
                "hype_score": hype_score,
                "popularity_score": popularity_score,
                "post_body": ai.get("post_text") if isinstance(
                    ai.get("post_text"), str) else "",
                "hook_ar": (ai.get("hook_ar").strip()[:60]
                            if isinstance(ai.get("hook_ar"), str) else ""),
                "duration": dur,
                "thumb_url": thumb_url,
                "sub_mode": sub_mode,
                "sub_lang": sub_lang,
                "queue_state": "pending",
                "retries": 0,
                "ig_retries": 0,
                "ig_native_failed": False,
                "tg_message_id": None,
                "tg_link": None,
                "tg_published_at": None,
                "queued_at": now_local().isoformat(),
            })
            known.add(vid)
            known_titles.add(title_key)
            added += 1
            save_queue(queue)
            save_history(history)
            logger.info(f"Queued trailer ({len(queue)} waiting, hype={hype_score}, subs={sub_mode}): {title_ar}")

    save_history(history)
    # Always log the collect outcome: a silent run must be
    # distinguishable from a dead pipeline in the run log.
    logger.info(f"Trailer collect done: {added} newly queued, "
                f"{len(queue)} waiting.")


# ============================== Publish ==============================
def _in_active_hours(hour):
    if ACTIVE_START_HOUR <= ACTIVE_END_HOUR:
        return ACTIVE_START_HOUR <= hour < ACTIVE_END_HOUR
    return hour >= ACTIVE_START_HOUR or hour < ACTIVE_END_HOUR


def publish_times(history, queue):
    times = [parse_ts(h.get("published_at")) for h in history if h.get("tg_published")]
    times += [parse_ts(q.get("tg_published_at")) for q in queue if q.get("tg_published_at")]
    return [t for t in times if t]


def can_publish_now(history, queue, now, force=False):
    if force:
        return True, ""
    if not _in_active_hours(now.hour):
        return False, f"خارج ساعات النشر ({ACTIVE_START_HOUR}:00-{ACTIVE_END_HOUR}:00)"
    times = publish_times(history, queue)
    if times:
        gap = (now - max(times)).total_seconds()
        needed = max(0, MIN_GAP_SECONDS - GAP_SLACK_SECONDS)
        if gap < needed:
            return False, f"الفاصل الزمني لم ينتهِ (باقي ~{int((needed - gap) // 60)} دقيقة)"
    today = [t for t in times if t.astimezone(now.tzinfo).date() == now.date()]
    if len(today) >= MAX_PER_DAY:
        return False, f"بلغنا الحد اليومي ({MAX_PER_DAY})"
    return True, ""


def order_pending(items, now):
    rank = {"official_ar": 0, "translate_en": 1, "none": 2}

    def score(it):
        queued = parse_ts(it.get("queued_at")) or now
        age_h = max(0.0, (now - queued).total_seconds() / 3600)
        freshness = 2.0 if age_h <= 24 else (1.0 if age_h <= 72 else 0.0)
        return (int(it.get("hype_score", 5) or 5)
                + 0.6 * int(it.get("popularity_score", 5) or 5)
                + freshness - 0.3 * rank.get(it.get("sub_mode", "none"), 2))

    return sorted(items, key=lambda it: (-score(it), it.get("queued_at", "")))


def _finalize(queue, history, item, status, **extra):
    if item in queue:
        queue.remove(item)
    entry = {
        "video_id": item["video_id"],
        "link": item["link"],
        "title_en": item["title_en"],
        "title_ar": item["title_ar"],
        "hype_score": item.get("hype_score", 5),
        "status": status,
    }
    if item.get("tg_message_id"):
        entry.setdefault("tg_published", True)
        entry.setdefault("tg_message_id", item.get("tg_message_id"))
        entry.setdefault("published_at", item.get("tg_published_at") or now_local().isoformat())
    entry.update(extra)
    history.append(entry)
    save_queue(queue)
    save_history(history)


async def publish_item(item, queue, history):
    if item.get("ig_state") == "uncertain" or item.get("ig_uncertain"):
        logger.warning(
            f"Skipping uncertain Reel (no re-post): {item.get('title_ar')}")
        _finalize(
            queue, history, item, "نُشر",
            tg_published=bool(item.get("tg_message_id")),
            ig_published=False, ig_mode="reel_uncertain", ig_uncertain=True,
            ig_container_id=item.get("ig_container_id"),
            tg_message_id=item.get("tg_message_id"),
            published_at=item.get("tg_published_at")
            or now_local().isoformat(),
        )
        return "published"
    need_tg = not item.get("tg_message_id")
    ig_mode = decide_ig_mode(item)
    need_ig_video = ig_mode == "reel"
    pad_black = True

    workdir = os.path.join(PREVIEW_DIR, item["video_id"]) if DRY_RUN else tempfile.mkdtemp(prefix="trailer_")
    workdir = os.path.abspath(workdir)
    os.makedirs(workdir, exist_ok=True)
    try:
        media = None
        if need_tg or need_ig_video:
            try:
                media = prepare_media(item, workdir, need_tg=need_tg, need_ig=need_ig_video, pad_black=pad_black)
            except RejectedVideo as e:
                if not need_tg and ig_mode != "off" and not DRY_RUN:
                    ig_ok, ig_info = ig_publish_image(
                        item["thumb_url"], build_ig_announce_caption(item, item.get("tg_link"))
                    )
                    _finalize(
                        queue, history, item, "نُشر",
                        tg_published=True, ig_published=bool(ig_ok),
                        ig_mode="announce" if ig_ok else "failed",
                        subs_used=item.get("subs_used"),
                        tg_message_id=item.get("tg_message_id"),
                        published_at=item.get("tg_published_at") or now_local().isoformat(),
                    )
                    return "published"
                # Never drop a trailer silently: log + alert with the
                # reason (e.g. a frame failed the safety check), so a
                # missing video is explained, not a mystery.
                logger.warning(
                    f"Trailer rejected ({e.label}: {e}): "
                    f"{item.get('title_ar')}")
                if not DRY_RUN:
                    _alert_admin(
                        "⚠️ AniScoop: رُفض تريلر «"
                        f"{item.get('title_ar', '')}» ({e.label}) "
                        "ولن يُنشر.")
                _finalize(queue, history, item, e.label)
                return "rejected"
            except YouTubeBlocked:
                return "blocked"
            except Exception as e:
                item["retries"] = item.get("retries", 0) + 1
                if item["retries"] >= MAX_RETRIES:
                    if not need_tg and ig_mode != "off" and not DRY_RUN:
                        ig_ok, ig_info = ig_publish_image(
                            item["thumb_url"], build_ig_announce_caption(item, item.get("tg_link"))
                        )
                        _finalize(
                            queue, history, item, "نُشر",
                            tg_published=True, ig_published=bool(ig_ok),
                            ig_mode="announce" if ig_ok else "failed",
                            subs_used=item.get("subs_used"),
                            tg_message_id=item.get("tg_message_id"),
                            published_at=item.get("tg_published_at") or now_local().isoformat(),
                        )
                        return "published"
                    _finalize(queue, history, item, "فشل - تعذّر تجهيز الفيديو")
                    return "failed"
                save_queue(queue)
                return "retry"

        used = media.subs_used if media else item.get("subs_used")
        item["subs_used"] = used

        if DRY_RUN:
            logger.info(f"[DRY-RUN] '{item['title_ar']}' | ig_mode={ig_mode}")
            return "published"

        if need_tg:
            try:
                msg_id = await tg_send_video(item, media, build_tg_caption(item, used))
            except Exception as e:
                if any(k in str(e).lower() for k in
                       ("timed out", "timeout", "network", "connection")):
                    _alert_admin("⚠️ AniScoop: إرسال تريلر Telegram غير "
                                 f"مؤكد «{item.get('title_ar','')}» — "
                                 "تحققي من القناة، لن يُعاد الإرسال.")
                    _finalize(queue, history, item, "نُشر",
                              tg_published=True, ig_published=False,
                              ig_mode="tg_uncertain", subs_used=used,
                              published_at=now_local().isoformat())
                    return "published"
                item["retries"] = item.get("retries", 0) + 1
                if item["retries"] >= MAX_RETRIES:
                    _finalize(queue, history, item, "فشل - تيليغرام")
                    _alert_admin("⚠️ AniScoop: فشل إرسال تريلر Telegram "
                                 f"نهائيًا «{item.get('title_ar','')}»")
                    return "failed"
                save_queue(queue)
                return "retry"
            item["tg_message_id"] = msg_id
            item["tg_link"] = tg_message_link(msg_id)
            item["tg_published_at"] = now_local().isoformat()
            item["retries"] = 0
            save_queue(queue)
            logger.info(f"Published to Telegram: {item['title_ar']}")

        ig_ok, ig_how, ig_info = False, "off", None
        tg_link = item.get("tg_link")

        if ig_mode == "reel":
            caption = build_ig_reel_caption(item, used, tg_link)
            if media and media.ig_path:
                ig_ok, ig_info = ig_publish_reel(media.ig_path, caption,
                                                 cover_url=item.get("thumb_url"))
                ig_how = "reel_9x16"
            else:
                ig_info = {"stage": "missing_media"}

            if not ig_ok and _ig_result_is_uncertain(ig_info):
                # The Reel may already be live. Finalize as uncertain and
                # remove from the queue: no automatic retry, no announce
                # fallback, so the same Reel can never post twice.
                item["ig_state"] = "uncertain"
                item["ig_uncertain_at"] = now_local().isoformat()
                logger.warning(
                    f"Reel uncertain, retry disabled: {item['title_ar']} "
                    f"| {ig_info}")
                _alert_admin("⚠️ AniScoop: ريل Instagram غير مؤكد "
                             f"«{item['title_ar']}» — تحققي هل ظهر في "
                             "الحساب؛ لن يُعاد نشره تلقائيًا.")
                _finalize(
                    queue, history, item, "نُشر",
                    tg_published=True, ig_published=False,
                    ig_mode="reel_uncertain", ig_uncertain=True,
                    ig_container_id=(ig_info or {}).get("container_id"),
                    ig_uncertain_reason=str(
                        (ig_info or {}).get("stage") or "uncertain"),
                    subs_used=used,
                    tg_message_id=item.get("tg_message_id"),
                    published_at=item.get("tg_published_at")
                    or now_local().isoformat(),
                )
                return "published"
            if not ig_ok:
                item["ig_retries"] = item.get("ig_retries", 0) + 1
                logger.warning(f"Reel failed ({item['ig_retries']}/{MAX_RETRIES}): {ig_info}")
                if item["ig_retries"] < MAX_RETRIES:
                    save_queue(queue)
                    return "published"
                ig_ok, ig_info = ig_publish_image(
                    item["thumb_url"], build_ig_announce_caption(item, tg_link)
                )
                ig_how = "announce" if ig_ok else "failed"
        elif ig_mode == "announce":
            ig_ok, ig_info = ig_publish_image(
                item["thumb_url"], build_ig_announce_caption(item, tg_link)
            )
            ig_how = "announce" if ig_ok else "failed"

        if ig_mode != "off" and not ig_ok:
            _alert_admin("⚠️ AniScoop: فشل Instagram للتريلر "
                         f"«{item['title_ar']}» بعد كل المحاولات؛ "
                         "تنشر في Telegram فقط.")
        _finalize(
            queue, history, item, "نُشر",
            tg_published=True, ig_published=bool(ig_ok), ig_mode=ig_how,
            subs_used=used, tg_message_id=item.get("tg_message_id"),
            published_at=item.get("tg_published_at") or now_local().isoformat(),
        )
        return "published"
    finally:
        if not DRY_RUN:
            shutil.rmtree(workdir, ignore_errors=True)


async def process_queue(force=False):
    queue, history = load_queue(), load_history()
    now = now_local()

    fresh = []
    for it in queue:
        queued = parse_ts(it.get("queued_at")) or now
        if not it.get("tg_message_id") and (now - queued).total_seconds() > ITEM_TTL_HOURS * 3600:
            history.append({"video_id": it["video_id"], "title_en": it["title_en"], "status": "منتهي الصلاحية"})
        else:
            fresh.append(it)
    if len(fresh) != len(queue):
        queue[:] = fresh
        save_queue(queue)
        save_history(history)

    if not queue:
        logger.info("Trailer queue empty; nothing to publish this run.")
        return

    # إعادة محاولة إنستغرام لعنصر واحد فقط في الدورة لتجنب التأخر الكبير
    ig_pending = [i for i in queue if i.get("tg_message_id")]
    # An IG-pending item whose download is blocked must not starve
    # everything behind it forever: alert once, try the next item,
    # and finalize it for manual posting after a week.
    for it in list(ig_pending):
        queued = parse_ts(it.get("queued_at")) or now
        if (now - queued).total_seconds() > 7 * 24 * 3600:
            _alert_admin(
                "⚠️ AniScoop: تريلر «" + str(it.get("title_ar", "")) +
                "» منشور في Telegram منذ أسبوع وInstagram لم يكتمل؛ "
                "أُغلق للنشر اليدوي.")
            _finalize(queue, history, it, "نُشر", tg_published=True,
                      ig_published=False, ig_mode="ig_failed_manual",
                      tg_message_id=it.get("tg_message_id"),
                      published_at=it.get("tg_published_at")
                      or now.isoformat())
    ig_pending = [i for i in queue if i.get("tg_message_id")]
    if ig_pending and (force or _in_active_hours(now.hour)):
        acted = False
        for it in ig_pending:
            result = await publish_item(it, queue, history)
            if result != "blocked":
                acted = True
                break
            if not it.get("blocked_alerted"):
                it["blocked_alerted"] = True
                save_queue(queue)
                _alert_admin(
                    "⚠️ AniScoop: تحميل تريلر «" +
                    str(it.get("title_ar", "")) +
                    "» محظور من YouTube؛ سيُجرَّب ما بعده ولن يوقف الطابور.")
        if acted:
            return  # one Instagram action per run; no back-to-back reel
        # Every IG-pending item is blocked: fall through so a new
        # trailer behind them still gets its turn this run.

    ok, why = can_publish_now(history, queue, now, force)
    if not ok:
        logger.info(f"No trailer publish this run: {why}")
        return

    pending = order_pending([i for i in queue if not i.get("tg_message_id")
                             and i.get("queue_state", "pending") == "pending"], now)
    attempts = 0
    for it in pending[:MAX_PUBLISH_ATTEMPTS_PER_RUN + 3]:
        if attempts >= MAX_PUBLISH_ATTEMPTS_PER_RUN:
            break
        result = await publish_item(it, queue, history)
        if result == "blocked":
            if not it.get("blocked_alerted"):
                it["blocked_alerted"] = True
                save_queue(queue)
                _alert_admin(
                    "⚠️ AniScoop: تحميل تريلر «" +
                    str(it.get("title_ar", "")) +
                    "» محظور من YouTube؛ سيُجرَّب ما بعده ولن يوقف الطابور.")
            continue
        if result == "published":
            break
        if result != "rejected":
            attempts += 1


def main():
    global DRY_RUN
    ap = argparse.ArgumentParser(description="AniScoop trailer publisher (standalone)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--collect-only", action="store_true")
    ap.add_argument("--publish-only", action="store_true")
    args = ap.parse_args()

    DRY_RUN = args.dry_run or os.getenv("TRAILER_DRY_RUN", "false").lower() == "true"
    force = args.force or os.getenv("TRAILER_FORCE", "false").lower() == "true"

    if not DRY_RUN:
        ensure_state_files()
    try:
        if not args.publish_only:
            collect_trailers()
        if not args.collect_only:
            asyncio.run(process_queue(force=force))
    except Exception as e:
        logger.error(f"Trailer cycle error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()