#!/usr/bin/env python3
"""
AniScoop Trailers — نشر الإعلانات التشويقية (Trailer / Teaser / PV) تلقائياً.

وحدة مستقلة تماماً عن main.py:
  * ملفات حالة خاصة:   trailer_queue.json  /  trailer_history.json
  * مصادر خاصة:        trailer_sources.json (قنوات يوتيوب الرسمية)
  * جدولة وشروط خاصة:   فاصل زمني، حد يومي، ساعات نشر (انظر قسم Scheduling)

المسار الكامل:
  collect  -> قنوات يوتيوب الرسمية -> فلترة -> Groq يكتب الوصف العربي -> فحص صورة الغلاف -> الطابور
  publish  -> تنزيل الفيديو -> فحص إطارات منه بنموذج الرؤية -> ترجمة (إن توفرت) محروقة على الفيديو
              -> تيليغرام (sendVideo)  ->  إنستغرام Reel (مع تحويل فوري لـ 9:16 بخلفية سوداء إن رفض المقاس الأصلي)
              -> فقط بعد استنفاد كل محاولات الريل (3 دورات): منشور صورة يخبر أن الفيديو متوفر على تيليغرام

الترجمة (بالأولوية):
  1) ترجمة عربية رسمية موجودة على يوتيوب
  2) ترجمة إنجليزية رسمية  -> تُترجم للعربية عبر Groq
  3) لا توجد ترجمة -> يُنشر الفيديو كما هو

الاستخدام:
  python trailers.py                 # دورة عادية (جمع + نشر إن حان الوقت)
  python trailers.py --dry-run       # كل شيء ما عدا النشر الفعلي وحفظ الحالة على القرص
  python trailers.py --force         # تجاهل الفاصل الزمني وساعات النشر (للتجربة)
  python trailers.py --collect-only
  python trailers.py --publish-only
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

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("AniScoop.Trailers")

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
# اختياري: اسم القناة العام (بدون @) لبناء رابط الرسالة الذي يوضع في منشور إنستغرام.
TELEGRAM_CHANNEL_USERNAME = os.getenv("TELEGRAM_CHANNEL_USERNAME", "")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
IG_USER_ID = os.getenv("IG_USER_ID")
IG_ACCESS_TOKEN = os.getenv("IG_ACCESS_TOKEN")
IG_API_VERSION = os.getenv("IG_API_VERSION", "v27.0")
# اختياري: ملف cookies بصيغة Netscape لتجاوز حظر البوتات في يوتيوب على خوادم GitHub.
YT_COOKIES_FILE = os.getenv("YT_COOKIES_FILE", "")

# ============================== Files ==============================
QUEUE_FILE = "trailer_queue.json"
HISTORY_FILE = "trailer_history.json"
SOURCES_FILE = "trailer_sources.json"
PREVIEW_DIR = "trailer_preview"  # يُستعمل في --dry-run فقط

# ============================== Scheduling (مستقل عن main.py) ==============================
TIMEZONE = os.getenv("TRAILER_TIMEZONE", "Africa/Algiers")
MIN_GAP_SECONDS = int(_env_float("TRAILER_MIN_GAP_HOURS", 3) * 3600)
GAP_SLACK_SECONDS = 15 * 60          # تسامح مع تأخّر جدولة GitHub
MAX_PER_DAY = _env_int("TRAILER_MAX_PER_DAY", 3)
ACTIVE_START_HOUR = _env_int("TRAILER_ACTIVE_START", 10)   # يشمل
ACTIVE_END_HOUR = _env_int("TRAILER_ACTIVE_END", 23)       # لا يشمل
QUEUE_MAX = 12
ITEM_TTL_HOURS = 24 * 7
STALE_PRIORITY_HOURS = 24            # بعد هذه المدة يتقدّم العنصر كي لا يُحبس في الطابور
SCAN_PER_SOURCE = 15
MAX_PUBLISH_ATTEMPTS_PER_RUN = 2
MAX_RETRIES = 3
HISTORY_KEEP = 300

# ============================== Video limits ==============================
MIN_VIDEO_SECONDS = 10
MAX_VIDEO_SECONDS = _env_int("TRAILER_MAX_SECONDS", 180)
IG_REEL_MAX_SECONDS = _env_int("TRAILER_IG_REEL_MAX_SECONDS", 180)
TG_MAX_BYTES = 48 * 1024 * 1024      # حد Bot API هو 50MB
IG_MAX_BYTES = 280 * 1024 * 1024

# reel (الافتراضي) | announce (منشور صورة فقط) | off
IG_MODE = os.getenv("TRAILER_IG_MODE", "reel").lower()
# true = 9:16 بخلفية ضبابية | false = الأبعاد الأصلية (مع تحوّل تلقائي لـ 9:16 بخلفية سوداء إذا رفض إنستغرام)
IG_VERTICAL = os.getenv("TRAILER_IG_VERTICAL", "false").lower() == "true"

TEXT_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
VISION_MODEL = os.getenv("TRAILER_VISION_MODEL", "qwen/qwen3.8-27b")

DEFAULT_SOURCES = [
    {"name": "Crunchyroll", "handle": "@Crunchyroll"},
    {"name": "Netflix Anime", "handle": "@NetflixAnime"},
    {"name": "Aniplex USA", "channel_id": "UCDb0peSmF5rLX7BvuTcJfCw"},
]

HASHTAGS = "#أنمي #تريلر #AniScoop #AnimeTrailer"

# خط الترجمة. Noto Sans Arabic إن وُجد، وإلا يختار fontconfig أي خط يدعم العربية.
SUB_STYLE = (
    "FontName=Noto Sans Arabic,FontSize=16,PrimaryColour=&H00FFFFFF,"
    "OutlineColour=&H00000000,BackColour=&H80000000,BorderStyle=1,"
    "Outline=1.6,Shadow=0,Alignment=2,MarginV=16"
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
_MEM_STORE = {}  # تخزين مؤقت في الذاكرة أثناء --dry-run حتى يرى النشر ما جمعه الجمع بدون تعديل القرص


# ============================== Errors ==============================
class YouTubeBlocked(Exception):
    """YouTube طلب تسجيل الدخول / اعتبر الطلب بوتاً."""


class RejectedVideo(Exception):
    """رفض نهائي (لا فائدة من إعادة المحاولة)."""
    label = "رُفض"


class UnsafeVideo(RejectedVideo):
    """أحد الإطارات لم يجتز فحص المحتوى العائلي."""
    label = "رُفض - محتوى غير آمن"


class BadDuration(RejectedVideo):
    """مدة الفيديو الفعلية خارج المسموح."""
    label = "رُفض - مدة غير مناسبة"


class TransientError(Exception):
    """فشل مؤقت (شبكة / تنزيل / API) يستحق إعادة المحاولة لاحقاً."""


# ============================== JSON / time helpers ==============================
def load_json(path, default):
    if DRY_RUN and path in _MEM_STORE:
        return json.loads(_MEM_STORE[path])
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        logger.warning(f"Failed to load {path}: {e}")
        return default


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


def _clean_title_ar(title_ar, kind):
    t = (title_ar or "").strip()
    k = (kind or "").strip()
    if not t or not k:
        return t
    # إزالة تكرار نوع العرض في بداية أو نهاية العنوان (مثل: "– إعلان تشويقي (PV)")
    t = re.sub(r"^\s*\[\s*" + re.escape(k) + r"\s*\]\s*", "", t).strip()
    t = re.sub(r"\s*[-–—|:]\s*" + re.escape(k) + r"\s*$", "", t).strip()
    return t or (title_ar or "").strip()


# ============================== Groq (text + vision) ==============================
_groq = None


def groq_client():
    global _groq
    if _groq is None:
        from groq import Groq
        _groq = Groq(api_key=GROQ_API_KEY)
    return _groq


def llm(prompt, max_tokens=2000):
    last = None
    for model in TEXT_MODELS:
        try:
            r = groq_client().chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=max_tokens,
            )
            return r.choices[0].message.content.strip()
        except Exception as e:
            last = e
            logger.warning(f"Model {model} failed: {e}")
    raise RuntimeError(f"All text models failed: {last}")


def vision_is_safe(data: bytes, content_type="image/jpeg"):
    """True = آمن، False = غير آمن، None = تعذّر الفحص (خطأ API) فيُعاد لاحقاً."""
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
        return bool(result.get("safe", False))
    except Exception as e:
        logger.warning(f"Vision safety check failed: {e}")
        return None


# ============================== YouTube (yt-dlp) ==============================
def _is_bot_block(msg):
    low = str(msg).lower()
    return "not a bot" in low or "sign in to confirm" in low


def ydl_base_opts():
    opts = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 30, "retries": 3}
    if YT_COOKIES_FILE and os.path.exists(YT_COOKIES_FILE):
        # yt-dlp قد يعيد كتابة الملف، لذا نعمل على نسخة مؤقتة.
        tmp = os.path.join(tempfile.gettempdir(), "yt_cookies_copy.txt")
        shutil.copyfile(YT_COOKIES_FILE, tmp)
        opts["cookiefile"] = tmp
    return opts


def load_sources():
    data = load_json(SOURCES_FILE, None)
    channels = (data or {}).get("channels") if isinstance(data, dict) else None
    return channels or DEFAULT_SOURCES


def source_url(src):
    if src.get("channel_id"):
        return f"https://www.youtube.com/channel/{src['channel_id']}/videos"
    handle = src.get("handle", "").lstrip("@")
    return f"https://www.youtube.com/@{handle}/videos"


def list_channel_videos(src, limit=SCAN_PER_SOURCE):
    """آخر فيديوهات القناة (الأحدث أولاً) بدون تنزيل أي شيء."""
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
    """الأولوية: عربي رسمي > إنجليزي رسمي (يُترجم) > لا شيء. الترجمة الآلية في يوتيوب لا تُستعمل."""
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
  "kind": "تريلر رسمي" or "تيزر" or "إعلان تشويقي (PV)",
  "hype_score": 1 to 10 integer,
  "title_ar": "Catchy, concise Arabic title. Keep the anime's official English/romaji name in Latin letters. Do NOT repeat the 'kind' label inside title_ar.",
  "post_text": "Crisp Arabic post (40 to 80 words): 1 short hook sentence, then 2 to 4 bullet points with '• ' for confirmed facts ONLY (release date, studio, platform, cast, theme song), separated by blank lines (\\n\\n), ending with 1 short Arabic engagement question. No URLs."
}}

STRICT RULES:
1. should_publish = true ONLY for official trailers / teasers / PVs / announcement trailers of an anime series, season, or film.
2. should_publish = false for: episodes, clips, openings/endings, reactions, reviews, recaps, interviews, event streams, merchandise, game-only or non-anime content, dubs, or an exact re-upload of the SAME trailer already listed below (a DIFFERENT/NEW trailer, PV, or theme-song trailer of the same anime IS allowed).
3. hype_score (integer 1 to 10): 9-10 = massive global franchise/sequel/film; 6-8 = popular seasonal anime or well-known studio; 4-5 = mid/standard anime; 1-3 = very obscure/minor project.
4. Only state facts present in the title/description below. NEVER invent dates, studios, cast, or plot. Do NOT add generic plot summaries for sequel seasons of famous anime unless needed for a brand-new series and present in the description. Omit missing details silently; no placeholders like "[TBD]".
5. Format song bullets cleanly without messy nested quotes/dashes (example: "• أغنية البداية: I'm not the Villain بأداء HANA").
6. Write "title_ar" and "post_text" in Arabic.

Recently published trailers:
{recent}

Video:
Channel: {meta.get('channel') or meta.get('uploader') or ''}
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
        "Keep proper names (anime titles, characters) in Latin letters. Keep each line short. "
        "Return ONLY a JSON array of strings with EXACTLY "
        f"{len(texts)} items, in the same order, no commentary.\n\n"
        + json.dumps(texts, ensure_ascii=False)
    )
    try:
        out = extract_json(llm(prompt, max_tokens=3000), "[")
        if isinstance(out, list) and len(out) == len(texts) and all(isinstance(x, str) for x in out):
            return [x.strip() for x in out]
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
    """يرجع (اسم ملف srt نسبي أو None, وسم الاستعمال)."""
    mode = item.get("sub_mode", "none")
    if mode == "none":
        return None, None
    found = glob.glob(os.path.join(workdir, "src.*.vtt")) + glob.glob(os.path.join(workdir, "src.*.srt"))
    if not found:
        logger.info("Subtitle track listed but not downloaded; continuing without subtitles.")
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


def encode_tg(workdir, src, srt, crf=26, max_h=720):
    out = "tg.mp4"
    vf = f"scale=-2:'min({max_h},trunc(ih/2)*2)'{_sub_filter(srt)}"
    run_cmd([
        "ffmpeg", "-y", "-loglevel", "error", "-i", src, "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-movflags", "+faststart", out,
    ], workdir)
    return os.path.join(workdir, out)


def encode_ig(workdir, src, srt, vertical=True, crf=24, pad_black=False, out="ig.mp4"):
    if pad_black:
        # إطار 9:16 بخلفية سوداء نظيفة مع وضع الترجمة على صورة الفيديو نفسها
        vf = (
            "scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2"
            f"{_sub_filter(srt)},"
            "pad=1080:1920:(ow-iw)/2:(oh-ih)/2:color=black,format=yuv420p"
        )
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-map", "0:v:0", "-vf", vf]
    elif vertical:
        fg = f"[b]scale=1080:-2{_sub_filter(srt)}[fg]"
        fc = (
            "[0:v]split=2[a][b];"
            "[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=25:3[bg];"
            f"{fg};[bg][fg]overlay=(W-w)/2:(H-h)/2,format=yuv420p[out]"
        )
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-filter_complex", fc, "-map", "[out]"]
    else:
        vf = f"scale=-2:'min(1080,trunc(ih/2)*2)'{_sub_filter(srt)}"
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-i", src, "-map", "0:v:0", "-vf", vf]
    cmd += [
        "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast", "-crf", str(crf),
        "-pix_fmt", "yuv420p", "-r", "30", "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        "-movflags", "+faststart", out,
    ]
    run_cmd(cmd, workdir)
    return os.path.join(workdir, out)


def check_frames_safe(workdir, src, duration, points=(0.12, 0.35, 0.6, 0.85)):
    """يستخرج إطارات من الفيديو ويفحصها. يرفع UnsafeVideo أو TransientError."""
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
        crf, max_h = 26, 720
        for _ in range(3):
            media.tg_path = encode_tg(workdir, src, srt, crf=crf, max_h=max_h)
            if os.path.getsize(media.tg_path) <= TG_MAX_BYTES:
                break
            crf, max_h = crf + 4, max(480, max_h - 120)
        else:
            raise TransientError("video still above Telegram size limit")
        out_h = min(max_h, h) if h else max_h
        media.height = out_h
        media.width = int(round(w * out_h / h / 2) * 2) if h else w

    if need_ig:
        media.ig_path = encode_ig(workdir, src, srt, vertical=IG_VERTICAL, pad_black=pad_black)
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
        return f"https://t.me/c/{cid[4:]}/{message_id}"  # يعمل لأعضاء القناة الخاصة فقط
    return None


def build_tg_caption(item, used):
    note = sub_note(used)
    parts = [f"🎬 <b>[{html.escape(item['kind'])}] {html.escape(item['title_ar'])}</b>",
             html.escape(item["post_body"])]
    if note:
        parts.append(note)
    parts.append(HASHTAGS)
    return "\n\n".join(parts)


def build_ig_reel_caption(item, used, tg_link):
    note = sub_note(used)
    parts = [f"🎬 [{item['kind']}] {item['title_ar']}", item["post_body"]]
    if note:
        parts.append(note)
    if tg_link:
        parts.append(f"📺 تابعوا المزيد على تيليغرام: {tg_link}")
    parts.append(HASHTAGS)
    return "\n\n".join(parts)[:2200]


def build_ig_announce_caption(item, tg_link):
    link_line = f"\n{tg_link}" if tg_link else "\nالرابط في البايو"
    parts = [
        f"🎬 [{item['kind']}] {item['title_ar']}",
        item["post_body"],
        f"📺 الفيديو متوفر الآن على قناتنا في تيليغرام 👇{link_line}",
        HASHTAGS,
    ]
    return "\n\n".join(parts)[:2200]


# ============================== Telegram ==============================
async def tg_send_video(item, media, caption_html):
    from telegram import Bot
    bot = Bot(token=TELEGRAM_BOT_TOKEN)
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
        await bot.send_message(chat_id=TELEGRAM_CHANNEL_ID, text=caption_html, parse_mode="HTML")
    return msg.message_id


# ============================== Instagram ==============================
def _ig_base():
    return f"https://graph.facebook.com/{IG_API_VERSION}"


def _ig_wait_finished(container_id, timeout=600, interval=10):
    """ينتظر معالجة إنستغرام للحاوية. يرجع (ok, تفاصيل)."""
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


def _ig_publish_container(container_id):
    r = requests.post(
        f"{_ig_base()}/{IG_USER_ID}/media_publish",
        data={"creation_id": container_id, "access_token": IG_ACCESS_TOKEN},
        timeout=60,
    ).json()
    return ("id" in r), r


def ig_publish_reel(path, caption):
    """رفع مباشر (resumable) بدون أي استضافة خارجية. يرجع (ok, تفاصيل)."""
    try:
        r1 = requests.post(
            f"{_ig_base()}/{IG_USER_ID}/media",
            data={"media_type": "REELS", "upload_type": "resumable", "caption": caption,
                  "share_to_feed": "true", "access_token": IG_ACCESS_TOKEN},
            timeout=60,
        ).json()
        cid = r1.get("id")
        if not cid:
            return False, {"stage": "create_container", "response": r1}
        uri = r1.get("uri") or f"https://rupload.facebook.com/ig-api-upload/{IG_API_VERSION}/{cid}"

        size = os.path.getsize(path)
        with open(path, "rb") as f:
            up = requests.post(
                uri,
                headers={"Authorization": f"OAuth {IG_ACCESS_TOKEN}", "offset": "0", "file_size": str(size)},
                data=f, timeout=900,
            )
        try:
            up_json = up.json()
        except ValueError:
            up_json = {"http_status": up.status_code, "body": up.text[:300]}
        if up.status_code >= 400 or "error" in up_json or not up_json.get("success", True):
            return False, {"stage": "upload", "response": up_json}

        ok, status = _ig_wait_finished(cid)
        if not ok:
            return False, {"stage": "processing", "response": status}
        ok, res = _ig_publish_container(cid)
        return ok, {"stage": "publish", "response": res}
    except Exception as e:
        return False, {"stage": "exception", "response": str(e)}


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


# ============================== Collect ==============================
def collect_trailers():
    history, queue = load_history(), load_queue()
    known = {h.get("video_id") for h in history} | {q.get("video_id") for q in queue}
    added = 0

    for src in load_sources():
        if len(queue) >= QUEUE_MAX:
            logger.info("Trailer queue is full; skipping collection.")
            break
        name = src.get("name") or src.get("handle") or src.get("channel_id")
        try:
            entries = list_channel_videos(src)
        except Exception as e:
            if _is_bot_block(e):
                logger.error("YouTube blocked this server (bot check). Add a YT_COOKIES secret. Stopping collection.")
                break
            logger.warning(f"Source '{name}' failed: {e}")
            continue

        for e in reversed(entries):  # الأقدم ثم الأحدث
            vid = e["id"]
            title = e.get("title") or ""
            if vid in known or len(queue) >= QUEUE_MAX:
                continue

            if not TRAILER_RE.search(title) or EXCLUDE_RE.search(title):
                history.append({"video_id": vid, "title_en": title, "status": "تخطي - ليس إعلاناً"})
                known.add(vid)
                continue

            try:
                meta = fetch_video_meta(vid)
            except YouTubeBlocked:
                logger.error("YouTube blocked this server (bot check). Add a YT_COOKIES secret. Stopping collection.")
                save_history(history)
                return
            except Exception as ex:
                logger.warning(f"Metadata failed for {vid}: {ex}")
                continue  # لا نسجّله، نعيد المحاولة في دورة لاحقة

            live_status = meta.get("live_status")
            if live_status in ("is_live", "is_upcoming"):
                continue
            if live_status in ("was_live", "post_live"):
                history.append({"video_id": vid, "title_en": title, "status": "تخطي - بث سابق"})
                known.add(vid)
                continue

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
            if not ai.get("should_publish"):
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
                continue  # تعذّر الفحص: نعيد لاحقاً
            if not verdict:
                history.append({"video_id": vid, "title_en": title, "status": "تخطي - صورة غير آمنة"})
                known.add(vid)
                save_history(history)
                continue

            kind = ai.get("kind", "تريلر رسمي")
            title_ar = _clean_title_ar(ai.get("title_ar", title), kind)
            try:
                hype_score = max(1, min(10, int(ai.get("hype_score", 5))))
            except (TypeError, ValueError):
                hype_score = 5

            sub_mode, sub_lang = pick_sub_track(meta)
            queue.append({
                "video_id": vid,
                "link": f"https://www.youtube.com/watch?v={vid}",
                "source": name,
                "title_en": title,
                "title_ar": title_ar,
                "kind": kind,
                "hype_score": hype_score,
                "post_body": ai.get("post_text", ""),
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
            added += 1
            save_queue(queue)
            save_history(history)
            logger.info(f"Queued trailer ({len(queue)} waiting, hype={hype_score}, subs={sub_mode}): {title_ar}")

    save_history(history)
    if added:
        logger.info(f"Newly queued trailers: {added}")


# ============================== Publish ==============================
def _in_active_hours(hour):
    if ACTIVE_START_HOUR <= ACTIVE_END_HOUR:
        return ACTIVE_START_HOUR <= hour < ACTIVE_END_HOUR
    return hour >= ACTIVE_START_HOUR or hour < ACTIVE_END_HOUR  # نافذة تعبر منتصف الليل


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

    def key(it):
        queued = parse_ts(it.get("queued_at")) or now
        stale = (now - queued).total_seconds() > STALE_PRIORITY_HOURS * 3600
        hype = int(it.get("hype_score", 5) or 5)
        return (0 if stale else 1, -hype, rank.get(it.get("sub_mode", "none"), 2), queued)

    return sorted(items, key=key)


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
    """يرجع: published | rejected | failed | retry | blocked."""
    need_tg = not item.get("tg_message_id")
    ig_mode = decide_ig_mode(item)
    need_ig_video = ig_mode == "reel"
    # إذا فشل المقاس الأصلي في محاولة سابقة، نستعمل مباشرة إطار 9:16 بخلفية سوداء
    pad_black = bool(item.get("ig_native_failed"))

    workdir = os.path.join(PREVIEW_DIR, item["video_id"]) if DRY_RUN else tempfile.mkdtemp(prefix="trailer_")
    workdir = os.path.abspath(workdir)  # ffmpeg يعمل بـ cwd=workdir لذا نحتاج مساراً مطلقاً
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
                    logger.warning(
                        f"Media rejected on IG retry ('{item['title_ar']}': {e}); "
                        f"announce fallback ok={ig_ok} info={ig_info}"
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
                logger.warning(f"Rejected '{item['title_ar']}': {e}")
                _finalize(queue, history, item, e.label)
                return "rejected"
            except YouTubeBlocked:
                logger.error("YouTube bot check blocked the download. Add/refresh the YT_COOKIES secret.")
                return "blocked"
            except Exception as e:
                item["retries"] = item.get("retries", 0) + 1
                logger.warning(f"Prepare failed ({item['retries']}/{MAX_RETRIES}) for '{item['title_ar']}': {e}")
                if item["retries"] >= MAX_RETRIES:
                    if not need_tg and ig_mode != "off" and not DRY_RUN:
                        ig_ok, ig_info = ig_publish_image(
                            item["thumb_url"], build_ig_announce_caption(item, item.get("tg_link"))
                        )
                        logger.warning(
                            f"Prepare failed permanently on IG retry ('{item['title_ar']}'); "
                            f"announce fallback ok={ig_ok} info={ig_info}"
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
            logger.info(
                f"[DRY-RUN] '{item['title_ar']}' | hype={item.get('hype_score', 5)} | subs={used} | "
                f"ig_mode={ig_mode} | pad_black={pad_black} | "
                f"tg={media.tg_path if media else None} | ig={media.ig_path if media else None}")
            return "published"

        # ---- Telegram ----
        if need_tg:
            try:
                msg_id = await tg_send_video(item, media, build_tg_caption(item, used))
            except Exception as e:
                item["retries"] = item.get("retries", 0) + 1
                logger.warning(f"Telegram failed ({item['retries']}/{MAX_RETRIES}) for '{item['title_ar']}': {e}")
                if item["retries"] >= MAX_RETRIES:
                    _finalize(queue, history, item, "فشل - تيليغرام")
                    return "failed"
                save_queue(queue)
                return "retry"
            item["tg_message_id"] = msg_id
            item["tg_link"] = tg_message_link(msg_id)
            item["tg_published_at"] = now_local().isoformat()
            item["retries"] = 0  # نصفر عدّاد التحضير ليحصل إنستغرام على كامل محاولاته
            save_queue(queue)    # نحفظ فوراً كي لا يُنشر على تيليغرام مرتين
            logger.info(f"Published to Telegram: {item['title_ar']}")

        # ---- Instagram ----
        ig_ok, ig_how, ig_info = False, "off", None
        tg_link = item.get("tg_link")

        if ig_mode == "off":
            logger.info("Instagram disabled or not configured; Telegram only.")
        elif ig_mode == "reel":
            caption = build_ig_reel_caption(item, used, tg_link)
            if media and media.ig_path:
                ig_ok, ig_info = ig_publish_reel(media.ig_path, caption)
                ig_how = "reel_9x16" if pad_black else "reel"
            else:
                ig_info = {"stage": "missing_media"}

            # إن فشل الريل العرضي الأصلي، نعيد الترميز فوراً لـ 9:16 بخلفية سوداء ونحاول في نفس التشغيل
            stage = ig_info.get("stage") if isinstance(ig_info, dict) else None
            if (not ig_ok) and (not pad_black) and media and media.src_name and stage != "create_container":
                logger.warning(
                    f"Initial Reel failed ({ig_info}); retrying immediately with 9:16 black canvas."
                )
                try:
                    fallback_path = encode_ig(
                        workdir, media.src_name, media.srt_name,
                        vertical=False, pad_black=True, out="ig_9x16.mp4",
                    )
                    if os.path.getsize(fallback_path) <= IG_MAX_BYTES:
                        ig_ok, ig_info = ig_publish_reel(fallback_path, caption)
                        ig_how = "reel_9x16"
                        if not ig_ok:
                            item["ig_native_failed"] = True
                    else:
                        logger.warning("9:16 black fallback exceeded IG_MAX_BYTES.")
                        ig_info = {"stage": "size_limit_9x16"}
                except Exception as fe:
                    logger.warning(f"9:16 black fallback error: {fe}")
                    ig_info = {"stage": "fallback_9x16_exception", "response": str(fe)}

            if ig_ok:
                logger.info(f"Instagram OK via {ig_how}: {item['title_ar']}")
            else:
                item["ig_retries"] = item.get("ig_retries", 0) + 1
                logger.warning(
                    f"Reel failed ({item['ig_retries']}/{MAX_RETRIES}): {ig_info}"
                )
                if item["ig_retries"] < MAX_RETRIES:
                    save_queue(queue)  # نُبقي العنصر لإعادة محاولة الريل فقط في الدورات القادمة
                    return "published"
                logger.warning("All Reel attempts exhausted; falling back to announcement post.")
                ig_ok, ig_info = ig_publish_image(
                    item["thumb_url"], build_ig_announce_caption(item, tg_link)
                )
                ig_how = "announce" if ig_ok else "failed"
                if ig_ok:
                    logger.info(f"Instagram OK via announce (last resort): {item['title_ar']}")
                else:
                    logger.warning(f"Instagram announce fallback also failed: {ig_info}")
        else:
            ig_ok, ig_info = ig_publish_image(
                item["thumb_url"], build_ig_announce_caption(item, tg_link)
            )
            ig_how = "announce" if ig_ok else "failed"
            if ig_ok:
                logger.info(f"Instagram OK via announce: {item['title_ar']}")
            else:
                item["ig_retries"] = item.get("ig_retries", 0) + 1
                logger.warning(f"Instagram announce failed ({item['ig_retries']}/{MAX_RETRIES}): {ig_info}")
                if item["ig_retries"] < MAX_RETRIES:
                    save_queue(queue)
                    return "published"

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

    # إزالة العناصر القديمة التي لم تُنشر على تيليغرام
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
        logger.info("Trailer queue is empty.")
        return

    # 1) عناصر نُشرت على تيليغرام وبقي إنستغرام: لا تخضع للفاصل الزمني
    for it in [i for i in queue if i.get("tg_message_id")]:
        await publish_item(it, queue, history)

    # 2) عنصر جديد إن سمحت الشروط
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
        logger.info(f"Publishing: {it['title_ar']} (hype={it.get('hype_score', 5)}, subs={it.get('sub_mode')})")
        result = await publish_item(it, queue, history)
        if result in ("published", "blocked"):
            break          # نجح، أو يوتيوب يحظر كل التنزيلات فلا فائدة من المتابعة
        if result != "rejected":
            attempts += 1  # الرفض سريع ولا يستهلك محاولة؛ الفشل يستهلكها


# ============================== Entry ==============================
def main():
    global DRY_RUN
    ap = argparse.ArgumentParser(description="AniScoop trailer publisher (standalone)")
    ap.add_argument("--dry-run", action="store_true", help="لا نشر ولا حفظ حالة على القرص")
    ap.add_argument("--force", action="store_true", help="تجاهل الفاصل وساعات النشر")
    ap.add_argument("--collect-only", action="store_true")
    ap.add_argument("--publish-only", action="store_true")
    args = ap.parse_args()

    DRY_RUN = args.dry_run or os.getenv("TRAILER_DRY_RUN", "false").lower() == "true"
    force = args.force or os.getenv("TRAILER_FORCE", "false").lower() == "true"

    logger.info(
        f"AniScoop Trailers started | dry_run={DRY_RUN} force={force} | gap={MIN_GAP_SECONDS // 3600}h "
        f"max/day={MAX_PER_DAY} hours={ACTIVE_START_HOUR}-{ACTIVE_END_HOUR} ({TIMEZONE}) "
        f"ig_mode={IG_MODE} ig_vertical={IG_VERTICAL} ig_max_s={IG_REEL_MAX_SECONDS}")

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