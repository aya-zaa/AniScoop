#!/usr/bin/env python3
"""AniScoop News — automated Arabic anime news for Telegram + Instagram.

Pipeline per run:
  1. Collect candidates from several anime RSS sources (newest first).
  2. Pre-score them (popular franchise / trending / news value) and skip
     low-value items without spending AI calls.
  3. AI analysis writes the Arabic post and scores hype/popularity.
  4. Queue ordered by final score — important news always goes first;
     reserve (mid) news only publishes if nothing better appeared for hours.
  5. Designed 1080x1350 JPEG carousel (>= 2 slides) -> Telegram album and
     the *same* carousel on Instagram. Instagram never falls back to a
     single undesigned image: if slide hosting fails, the item stays
     finalized as ig_failed_manual (never retried next run) and the
     admin is notified once to post it manually from Telegram.
"""

import argparse
import asyncio
import base64
import hashlib
import html
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from groq import Groq
from openai import OpenAI
from telegram import Bot, InputMediaPhoto
from telegram.request import HTTPXRequest

from log_scrub import install_log_scrub, scrub_text
from log_scrub import install_log_scrub, scrub_text
from media_builder import (
    BASE_DIR,
    export_slides,
    image_looks_meaningless,
    is_high_priority_news,
    is_public_image_ready,
    is_valid_image,
    load_image,
    matched_popular_anime,
    upgrade_image_url,
)

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("AniScoop")
install_log_scrub()
install_log_scrub()

load_dotenv()
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHANNEL_ID = os.getenv("TELEGRAM_CHANNEL_ID")
ADMIN_CHAT_ID = os.getenv("ADMIN_CHAT_ID")
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY")
IG_USER_ID = os.getenv("IG_USER_ID")
IG_ACCESS_TOKEN = os.getenv("IG_ACCESS_TOKEN")
IG_API_VERSION = os.getenv("IG_API_VERSION", "v27.0")
PUBLIC_MEDIA_BASE_URL = os.getenv("PUBLIC_MEDIA_BASE_URL", "").rstrip("/")

HISTORY_FILE = "anime_history.json"
QUEUE_FILE = "anime_queue.json"
SLIDES_WORK_DIR = BASE_DIR / "out_slides"
TIMEZONE = ZoneInfo(os.getenv("ANISCOOP_TIMEZONE", "Africa/Algiers"))

# --- Publishing rhythm (Africa/Algiers audience peaks; see bot.yml cron) ---
CHECK_INTERVAL_SECONDS = 1800
NORMAL_GAP_SECONDS = int(float(os.getenv("NEWS_NORMAL_GAP_HOURS", "2")) * 3600)
URGENT_GAP_SECONDS = int(float(os.getenv("NEWS_URGENT_GAP_MINUTES", "20")) * 60)
MAX_NEWS_PER_DAY = int(os.getenv("NEWS_MAX_PER_DAY", "6"))
RESERVE_AFTER_HOURS = float(os.getenv("NEWS_RESERVE_AFTER_HOURS", "6"))
MAX_RETRIES = 3
MIN_FINAL_SCORE = float(os.getenv("NEWS_MIN_FINAL_SCORE", "10.5"))
RESERVE_FINAL_SCORE = float(os.getenv("NEWS_RESERVE_FINAL_SCORE", "8.0"))
MAX_AI_ANALYSES_PER_RUN = int(os.getenv("NEWS_MAX_AI_PER_RUN", "6"))
QUEUE_MAX = 30

client = Groq(api_key=GROQ_API_KEY, timeout=60, max_retries=0) if GROQ_API_KEY else None
openrouter_client = (
    OpenAI(base_url="https://openrouter.ai/api/v1", api_key=OPENROUTER_API_KEY, timeout=60, max_retries=0,
           default_headers={"HTTP-Referer": "https://github.com/aya-zaa/AniScoop",
                            "X-Title": "AniScoop"})
    if OPENROUTER_API_KEY else None
)

TEXT_MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
OPENROUTER_TEXT_MODELS = [
    m.strip() for m in os.getenv(
        "OPENROUTER_TEXT_MODELS",
        "openrouter/free").split(",") if m.strip()
]
VISION_MODEL = os.getenv("VISION_MODEL", "qwen/qwen3.8-27b")
OPENROUTER_VISION_MODELS = [
    m.strip() for m in os.getenv(
        "OPENROUTER_VISION_MODELS",
        "google/gemma-4-31b-it:free,nvidia/nemotron-3.5-super-vl:free,"
        "openrouter/free").split(",") if m.strip()
]

# --- News sources: trusted + fast + popular with the Arabic audience -------
# weight = editorial trust/speed; scan = entries inspected per run.
RSS_SOURCES = [
    # ANN news-only feed: announcements without reviews/articles noise.
    {"name": "Anime News Network", "weight": 3.0, "scan": 14,
     "url": "https://www.animenewsnetwork.com/newsfeed/rss.xml"},
    {"name": "Crunchyroll", "weight": 3.0, "scan": 12,
     "url": "https://cr-news-api-service.prd.crunchyrollsvc.com/v1/en-US/rss"},
    {"name": "Anime Corner", "weight": 2.5, "scan": 12,
     "url": "https://animecorner.me/feed/"},
    {"name": "MyAnimeList News", "weight": 2.5, "scan": 10,
     "url": "https://myanimelist.net/rss/news.xml"},
    # Supplementary, lower weight: big-franchise coverage, but listicles
    # and manga spoilers must be filtered hard before publishing.
    {"name": "ComicBook Anime", "weight": 1.0, "scan": 8,
     "url": "https://comicbook.com/category/anime/feed/"},
    # Anime category only — Siliconera's main feed is mostly gaming.
    {"name": "Siliconera Anime", "weight": 1.2, "scan": 6,
     "url": "https://www.siliconera.com/category/anime/feed/"},
    {"name": "Anime Herald", "weight": 1.0, "scan": 4,
     "url": "https://www.animeherald.com/feed/"},
]

HIGH_VALUE_RE = re.compile(
    r"\b(season|sequel|movie|film|trailer|teaser|pv|key visual|poster|"
    r"premiere|release date|announced|announces|delay|delayed|cast|staff|"
    r"final season|new anime|anime adaptation|box office|record|"
    r"manga ends|final chapter|milestone|copies|million)\b", re.I)
LOW_VALUE_RE = re.compile(
    r"\b(merch|merchandise|figure|figurine|cafe|collaboration goods|"
    r"ranking|top \d+|review|interview|cosplay|plush|keychain|"
    r"streaming adds|catalog|blu-ray|dvd|soundtrack|concert|exhibition|"
    r"pop-up|pop up|lottery|prize|spoiler|spoilers|leak reveals|"
    r"chapter \d+ spoilers|powers ranked|strongest characters)\b", re.I)


def now_local() -> datetime:
    return datetime.now(TIMEZONE)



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


def _clean_title_no_brackets(title: str) -> str:
    cleaned = re.sub(r"^\s*\[[^\]]+\]\s*", "", (title or "").strip()).strip()
    return cleaned or (title or "").strip()


# --------------------------------------------------------------------------- #
# JSON state
# --------------------------------------------------------------------------- #
def load_json(path, default):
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
        # Corrupt state treated as empty would reset dedupe, daily
        # caps and gaps and could republish. Preserve the evidence
        # and stop this cycle instead of starting from zero.
        try:
            os.replace(path, f"{path}.corrupt")
        except OSError:
            pass
        raise RuntimeError(
            f"Corrupt bot state {path} ({e}); kept as {path}.corrupt, "
            "refusing to publish from a reset state") from e


def save_json(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def load_history():
    return load_json(HISTORY_FILE, [])


def save_history(history):
    save_json(HISTORY_FILE, history[-1000:])  # dedupe window is 21 days


def load_queue():
    return load_json(QUEUE_FILE, [])


def save_queue(queue):
    save_json(QUEUE_FILE, queue)


def _sanitize_error(text) -> str:
    """Never let a token ride into logs, alerts or saved history."""
    return scrub_text(text)


def _alert_admin_sync(text: str) -> None:
    if not (TELEGRAM_BOT_TOKEN and ADMIN_CHAT_ID):
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            data={"chat_id": ADMIN_CHAT_ID, "text": text[:3500]},
            timeout=15)
    except Exception as e:
        logger.warning("Admin alert failed: %s", _sanitize_error(e))


# --------------------------------------------------------------------------- #
# AI helpers
# --------------------------------------------------------------------------- #
def _extract_json_object(raw):
    start, end = raw.find("{"), raw.rfind("}") + 1
    if start < 0 or end <= start:
        raise ValueError("No JSON object found in model output")
    return json.loads(raw[start:end])


def _is_rate_limit_error(err: Exception) -> bool:
    txt = str(err).lower()
    return "429" in txt or "rate_limit" in txt or "tokens per day" in txt


def _chat_completion_with_fallback(messages, *, groq_models, openrouter_models,
                                   max_tokens, role_label):
    last_error, saw_rate_limit = None, False
    providers = []
    if client:
        providers.append(("Groq", client, groq_models))
    if openrouter_client:
        providers.append(("OpenRouter", openrouter_client, openrouter_models))
    for provider_name, provider, models in providers:
        for model_name in models:
            try:
                resp = provider.chat.completions.create(
                    model=model_name, messages=messages, max_tokens=max_tokens)
                content = (resp.choices[0].message.content or "").strip()
                if content:
                    return content
                raise ValueError(f"Empty response content from {provider_name}")
            except Exception as e:
                last_error = e
                saw_rate_limit = saw_rate_limit or _is_rate_limit_error(e)
                logger.warning("[%s] %s %s failed: %s",
                               role_label, provider_name, model_name, e)
    if saw_rate_limit:
        raise RuntimeError(f"RATE_LIMIT_429: {last_error}")
    raise RuntimeError(f"[{role_label}] All providers/models failed: {last_error}")


# --------------------------------------------------------------------------- #
# Trending signals (AniList + Jikan, no API key needed)
# --------------------------------------------------------------------------- #
_trending_cache: set[str] | None = None


def fetch_trending_titles() -> set[str]:
    global _trending_cache
    if _trending_cache is not None:
        return _trending_cache
    titles: set[str] = set()
    try:
        query = ("query { Page(perPage: 30) { media(type: ANIME, "
                 "sort: TRENDING_DESC) { title { romaji english } } } }")
        r = requests.post("https://graphql.anilist.co", json={"query": query},
                          timeout=10)
        for media in r.json()["data"]["Page"]["media"]:
            for name in (media["title"].get("romaji"), media["title"].get("english")):
                if name:
                    titles.add(name.lower())
    except Exception as e:
        logger.debug("AniList trending unavailable: %s", e)
    try:
        r = requests.get("https://api.jikan.moe/v4/top/anime",
                         params={"filter": "airing", "limit": 25}, timeout=10)
        for anime in r.json().get("data", []):
            for name in (anime.get("title"), anime.get("title_english")):
                if name:
                    titles.add(name.lower())
    except Exception as e:
        logger.debug("Jikan top unavailable: %s", e)
    _trending_cache = titles
    logger.info("Trending titles loaded: %d", len(titles))
    return titles


def _matches_trending(title_en: str, trending: set[str]) -> bool:
    low = title_en.lower()
    return any(len(t) >= 5 and t in low for t in trending)


# --------------------------------------------------------------------------- #
# Images: largest safe candidate wins
# --------------------------------------------------------------------------- #
def extract_image_candidates(entry) -> list[str]:
    if isinstance(entry, dict) and entry.get("_images"):
        return list(entry["_images"])
    candidates: list[str] = []

    def add(url):
        if url and isinstance(url, str) and url.startswith("http") \
                and url not in candidates:
            candidates.append(url)

    for key in ("media_content", "media_thumbnail"):
        for media in entry.get(key) or []:
            add(media.get("url"))
    summary_html = entry.get("summary", "") or entry.get("description", "")
    if "<img" in summary_html:
        soup = BeautifulSoup(summary_html, "html.parser")
        for img in soup.find_all("img"):
            add(img.get("src"))
    link = entry.get("link", "")
    if link:
        try:
            r = requests.get(link, timeout=10, headers={"User-Agent": "Mozilla/5.0"})
            soup = BeautifulSoup(r.text, "html.parser")
            # og:image only: scraping every <img> on the article page
            # pulls related-story thumbnails (e.g. a Halo-style soldier
            # photo on a One Piece story) that outrank the real poster
            # by size. RSS media + summary images + og:image are the
            # only article images tied to this story.
            og = soup.find("meta", property="og:image")
            if og:
                add(og.get("content"))
        except Exception:
            pass
    return candidates


def _clean_anime_query(title_en: str) -> str:
    stop = {"season", "part", "cour", "anime", "announced", "announces",
            "trailer", "pv", "teaser", "visual", "key", "episode", "episodes",
            "film", "movie", "ova", "oad"}
    tokens = []
    for raw in re.split(r"[:\-–—|]", title_en)[0].split():
        low = raw.lower().strip("()[]\"',.")
        if low and low not in stop and not low.isdigit():
            tokens.append(raw.strip("()[]\"',."))
    return " ".join(tokens[:6]) or " ".join(title_en.split()[:3])


SUPPLEMENTARY_SOURCES = {"ComicBook Anime", "Siliconera Anime",
                         "Anime Herald"}


def _norm_title(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).strip()


def _match_score(query: str, names) -> int:
    """How surely a catalogue entry is the queried title (0-100).

    Exact romaji/english/synonym match wins; a title that merely
    extends the query (sequel/movie entry) scores lower the more it
    adds, so the plain series beats its spin-offs for a general
    search while a specific season/movie query still finds its entry.
    """
    q = _norm_title(query)
    if len(q) < 3:
        return 0
    best = 0
    for name in names or []:
        n = _norm_title(name or "")
        if not n:
            continue
        if n == q:
            best = max(best, 100)
        elif n.startswith(q + " "):
            best = max(best, 88 - 3 * len(n[len(q):].split()))
        elif q.startswith(n + " "):
            best = max(best, 72 - 3 * len(q[len(n):].split()))
    return best


def _title_matches(query: str, names) -> bool:
    """True when a catalogue title really is the queried anime."""
    return _match_score(query, names) >= 70


def _dedupe(urls) -> list[str]:
    out = []
    for url in urls or []:
        if url and isinstance(url, str) and url.startswith("http") \
                and url not in out:
            out.append(url)
    return out


# --- Catalogue searches (AniList / Jikan / Kitsu, no API key) ------------ #
# Every search verifies the entry's romaji/english/synonym titles
# against the query before taking its artwork, so a similarly named
# anime never supplies the picture.

def _anilist_media_candidates(query: str) -> list[str]:
    if not query:
        return []
    try:
        gql = ("query ($s: String) { Page(perPage: 8) { media("
               "search: $s, type: ANIME, sort: POPULARITY_DESC) { "
               "title { romaji english } synonyms format "
               "coverImage { extraLarge large } bannerImage } } }")
        r = requests.post("https://graphql.anilist.co",
                          json={"query": gql, "variables": {"s": query}},
                          timeout=10)
        best, best_score = None, 69
        for media in r.json()["data"]["Page"]["media"]:
            titles = [media["title"].get("romaji"),
                      media["title"].get("english")]
            titles += media.get("synonyms") or []
            score = _match_score(query, titles)
            if score > best_score:
                best, best_score = media, score
        if not best:
            return []
        cover = best.get("coverImage") or {}
        return _dedupe([cover.get("extraLarge"), cover.get("large"),
                        best.get("bannerImage")])
    except Exception:
        return []


def _jikan_media_candidates(query: str, movie: bool = False) -> list[str]:
    if not query:
        return []
    try:
        params = {"q": query, "limit": 8, "order_by": "members",
                  "sort": "desc"}
        if movie:
            params["type"] = "movie"
        r = requests.get("https://api.jikan.moe/v4/anime",
                         params=params, timeout=10)
        best, best_score = None, 69
        for anime in r.json().get("data", []):
            names = [anime.get("title"), anime.get("title_english"),
                     anime.get("title_japanese")]
            names += [t.get("title") for t in anime.get("titles", [])]
            names += anime.get("title_synonyms") or []
            score = _match_score(query, names)
            if score > best_score:
                best, best_score = anime, score
        if not best:
            return []
        images = best.get("images", {})
        urls = [images.get(fmt, {}).get("large_image_url")
                for fmt in ("jpg", "webp")]
        # Extra official pictures for this exact entry (key visuals).
        try:
            pics = requests.get(
                f"https://api.jikan.moe/v4/anime/{best['mal_id']}/pictures",
                timeout=10)
            for pic in pics.json().get("data", [])[:4]:
                urls.append(pic.get("jpg", {}).get("large_image_url"))
        except Exception:
            pass
        return _dedupe(urls)
    except Exception:
        return []


def _kitsu_media_candidates(query: str) -> list[str]:
    if not query:
        return []
    try:
        r = requests.get(
            "https://kitsu.io/api/edge/anime",
            params={"filter[text]": query, "page[limit]": 8},
            headers={"Accept": "application/vnd.api+json"}, timeout=10)
        best, best_score = None, 69
        for anime in r.json().get("data", []):
            attrs = anime.get("attributes", {})
            names = [attrs.get("canonicalTitle")]
            names += list((attrs.get("titles") or {}).values())
            names += attrs.get("abbreviatedTitles") or []
            score = _match_score(query, names)
            if score > best_score:
                best, best_score = attrs, score
        if not best:
            return []
        poster = best.get("posterImage") or {}
        cover = best.get("coverImage") or {}
        # Original first: the complete poster at its real dimensions,
        # not a resized or cropped variant of it.
        return _dedupe([poster.get("original"), poster.get("large"),
                        cover.get("original"), cover.get("large")])
    except Exception:
        return []


def _catalogue_candidates(queries, movie: bool = False) -> list[str]:
    """Artwork for the first query that a catalogue verifies.

    Queries are ordered most-specific first (exact season/movie title,
    then phrasing variants); AniList, then Jikan, then Kitsu answer
    each query before moving to a vaguer one.
    """
    for query in queries:
        for finder in (_anilist_media_candidates,
                       lambda q: _jikan_media_candidates(q, movie),
                       _kitsu_media_candidates):
            urls = finder(query)
            if urls:
                return urls
    return []


# --- Character artwork: the person the story is about -------------------- #

def _character_name_matches(query: str, names) -> bool:
    q = _norm_title(query)
    if len(q) < 3:
        return False
    for name in names or []:
        n = _norm_title(name or "")
        if n and (n == q or n.split()[-1:] == [q]
                  or q.split()[-1:] == [n]):
            return True
    return False


def _anilist_character_candidates(character: str, anime: str) -> list[str]:
    try:
        gql = ("query ($s: String) { Page(perPage: 5) { characters("
               "search: $s, sort: FAVOURITES_DESC) { "
               "name { full alternative } image { large medium } "
               "media(perPage: 10) { nodes { title { romaji english } "
               "synonyms } } } } }")
        r = requests.post("https://graphql.anilist.co",
                          json={"query": gql,
                                "variables": {"s": character}},
                          timeout=10)
        for char in r.json()["data"]["Page"]["characters"]:
            names = [char["name"].get("full")]
            names += char["name"].get("alternative") or []
            if not _character_name_matches(character, names):
                continue
            if anime:
                works = []
                for node in (char.get("media") or {}).get("nodes", []):
                    works += [node["title"].get("romaji"),
                              node["title"].get("english")]
                    works += node.get("synonyms") or []
                if not _title_matches(anime, works):
                    continue  # same name, different franchise
            image = char.get("image") or {}
            urls = _dedupe([image.get("large"), image.get("medium")])
            if urls:
                return urls
    except Exception:
        pass
    return []


def _jikan_character_candidates(character: str, anime: str) -> list[str]:
    try:
        r = requests.get("https://api.jikan.moe/v4/characters",
                         params={"q": character, "limit": 5,
                                 "order_by": "favorites", "sort": "desc"},
                         timeout=10)
        for char in r.json().get("data", []):
            names = [char.get("name")] + (char.get("nicknames") or [])
            if not _character_name_matches(character, names):
                continue
            if anime:
                works = [(a.get("anime") or {}).get("title")
                         for a in char.get("anime", [])]
                if not _title_matches(anime, works):
                    continue
            images = char.get("images", {})
            urls = _dedupe([images.get(fmt, {}).get("image_url")
                            for fmt in ("jpg", "webp")])
            if urls:
                return urls
    except Exception:
        pass
    return []


def _kitsu_character_candidates(character: str, anime: str) -> list[str]:
    try:
        headers = {"Accept": "application/vnd.api+json"}
        r = requests.get(
            "https://kitsu.io/api/edge/characters",
            params={"filter[name]": character, "page[limit]": 5},
            headers=headers, timeout=10)
        for char in r.json().get("data", []):
            attrs = char.get("attributes", {})
            names = [attrs.get("name")] + list(attrs.get("names") or {})
            if not _character_name_matches(character, names):
                continue
            if anime:
                rel = requests.get(
                    "https://kitsu.io/api/edge/characters/"
                    f"{char['id']}/media-characters",
                    params={"include": "media", "page[limit]": 10},
                    headers=headers, timeout=10)
                works = []
                for inc in rel.json().get("included", []):
                    a = inc.get("attributes", {})
                    works.append(a.get("canonicalTitle"))
                    works += list((a.get("titles") or {}).values())
                if not _title_matches(anime, works):
                    continue
            image = attrs.get("image") or {}
            urls = _dedupe([image.get("original"), image.get("large")])
            if urls:
                return urls
    except Exception:
        pass
    return []


def _character_candidates(character: str, anime: str) -> list[str]:
    for finder in (_anilist_character_candidates,
                   _jikan_character_candidates,
                   _kitsu_character_candidates):
        urls = finder(character, anime)
        if urls:
            return urls
    return []


# --- What exactly is this story about? ----------------------------------- #

def _ordinal(n: int) -> str:
    suffix = "th" if 11 <= n % 100 <= 13 else \
        {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n}{suffix}"


def _event_queries(anime: str, title_en: str, news_type: str = "",
                   event_query: str = "") -> list[str]:
    """Catalogue queries for the specific event, most exact first.

    A new-season story searches the season's own entry, a film story
    the film's entry; only when no specific entry exists does the
    search fall back to the series poster.
    """
    queries = []
    event_query = (event_query or "").strip()
    if event_query and _norm_title(event_query) != _norm_title(anime):
        queries.append(event_query)
    season = _season_number(f"{title_en} {event_query}")
    if season and anime:
        queries += [f"{anime} {_ordinal(season)} Season",
                    f"{anime} Season {season}",
                    f"{anime} {season}"]
    if anime and re.search(r"final season", f"{title_en} {event_query}",
                           re.I):
        queries.append(f"{anime} Final Season")
    if (news_type or "").lower() == "movie" and anime and not queries:
        queries.append(f"{anime} Movie")
    return list(dict.fromkeys(queries))


def _subjects_from_title(title_en: str) -> list[str]:
    """Character names the headline itself names (AI list is primary)."""
    out = []
    for pattern in (r"\brole of ([A-Z][a-z]+(?: [A-Z][a-z]+)?)",
                    r"\bcharacter ([A-Z][a-z]+(?: [A-Z][a-z]+)?)"):
        m = re.search(pattern, title_en or "")
        if m and m.group(1) not in out:
            out.append(m.group(1))
    return out


def check_image_safety(image_url, anime_name: str = "",
                       subject: str = "",
                       require_poster: bool = False) -> tuple[bool, bool]:
    """(safe_and_relevant, rate_limited).

    Family-friendly vision filter; the image must also plausibly be
    of this story: the named character/event when known, else the
    anime. Live-action photos, video-game renders (e.g. armoured
    soldiers) and unrelated franchises are rejected even when
    family-safe. With require_poster (a poster/key-visual story)
    vision must additionally confirm the image really is the
    official poster/key visual of this anime/season — title/logo
    lettering or official key-visual composition — so a screenshot,
    fan art, manga panel or plain character portrait is never
    published as "the poster".
    """
    if not image_url:
        return False, False
    try:
        img_resp = requests.get(image_url, timeout=15,
                                headers={"User-Agent": "Mozilla/5.0"})
        img_resp.raise_for_status()
        if len(img_resp.content) > 12 * 1024 * 1024:
            return False, False
        content_type = img_resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
        if not content_type.startswith("image/"):
            return False, False
        data_url = (f"data:{content_type};base64,"
                    + base64.b64encode(img_resp.content).decode("utf-8"))
        relevance = ""
        if subject or anime_name:
            target = subject or f'the anime "{anime_name}"'
            relevance = (
                f" The news is about {target}. Set relevant=false if "
                "the image does not plausibly depict that: unrelated "
                "characters or franchise, live-action photography, or "
                "a video-game / CGI render (e.g. armoured soldiers) "
                "that is not artwork from this anime.")
        poster_rule = ""
        if require_poster:
            poster_rule = (
                f" This story announces a poster/key visual for "
                f"{subject or anime_name}. Set is_poster=true ONLY if "
                "the image really is that official poster or key "
                "visual: official artwork composed as a poster/key "
                "visual, typically with the title/logo lettering, "
                "release text or a deliberate promotional composition. "
                "Set is_poster=false for an episode screenshot or "
                "still, fan art, a manga panel/page, a plain "
                "character portrait or cutout, merchandise, or a "
                "poster of a different anime/season.")
        messages = [{"role": "user", "content": [
            {"type": "text", "text": (
                "Inspect this image strictly for a family-friendly anime "
                "news audience. Set safe=false for nudity, revealing "
                "outfits, suggestive poses, ecchi/fanservice, gore or "
                "explicit content. Set meaningful=false if the picture "
                "is distorted, thresholded black-and-white, mostly blank "
                "or empty, unreadable, or so degraded it reads as broken "
                "rather than as artwork worth showing, even if it belongs "
                "to this anime." + relevance + poster_rule +
                " Reply with ONLY a JSON object: "
                "{\"safe\": true, \"relevant\": true, "
                "\"meaningful\": true, \"is_poster\": true} "
                "with booleans.")},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]}]
        raw = _chat_completion_with_fallback(
            messages, groq_models=[VISION_MODEL],
            openrouter_models=OPENROUTER_VISION_MODELS,
            max_tokens=150, role_label="vision")
        verdict = _extract_json_object(raw)
        # Strict: the string "false" is truthy in Python and must
        # never pass a safety verdict.
        ok = verdict.get("safe") is True and \
            verdict.get("meaningful") is True
        if subject or anime_name:
            ok = ok and verdict.get("relevant") is True
        if require_poster:
            ok = ok and verdict.get("is_poster") is True
        return ok, False
    except Exception as e:
        return False, _is_rate_limit_error(e)


def _image_completeness(img) -> float:
    """How complete/usable a candidate is as the slide's picture.

    Within one stage, the full original artwork beats a cropped
    variant of it: posters are portrait, while article/CDN versions
    of the same poster are often landscape crops (e.g. 1200x630),
    so portrait shape counts extra and raw area is capped at the
    slide size so a huge banner cannot outrank a complete poster.
    """
    area = min(img.width * img.height, 1080 * 1350)
    portrait_bonus = 1.6 if img.height > img.width else 1.0
    return area * portrait_bonus


# Vision budget is per item (reset in get_best_safe_image): a global
# pool was exhausted by earlier items and later ones published with
# no picture at all.
_VISION_BUDGET_PER_ITEM = 8
_VISION_CHECKS_LEFT = [_VISION_BUDGET_PER_ITEM]


def _first_safe(candidates, anime_name="", subject="",
                require_poster=False, exclude_hashes=None):
    """First family-safe relevant candidate, most complete first.

    Stage order is meaning (character before poster, exact entry
    before series), but within a stage candidates are ranked by
    completeness — highest resolution at the poster's real
    (portrait) dimensions before a landscape crop of the same art —
    and only then vision-checked, so quota is spent on the best
    picture first. A safe small image is kept as fallback while
    later candidates are checked.
    """
    ranked = []
    for position, url in enumerate(candidates[:6]):
        if exclude_hashes and image_already_used(
                image_hashes(url), [{"image_hashes": exclude_hashes}]):
            continue
        img = load_image(url)  # tries upgraded full-size variant first
        if img and image_looks_meaningless(img):
            # Distorted/blank picture: skip before spending vision
            # quota and fall through to the next candidate/source.
            logger.info("Meaningless image skipped locally: %s", url[:120])
            continue
        if img:
            ranked.append((-_image_completeness(img), position, url,
                           img.width))
    ranked.sort()
    fallback = None
    for _score, _pos, url, width in ranked:
        # Portrait completeness ranking already puts a real poster
        # ahead of landscape crops; a landscape candidate can still
        # win when vision confirms it is the official key visual.
        # Return the exact URL that passed: if the upgraded variant
        # was rejected but the original accepted, the slide builder
        # must not silently re-upgrade back to the rejected image.
        accepted = None
        # One vision call per candidate, on the exact variant that
        # will be published. Checking the upgraded variant and then
        # the original doubled quota use and caused 429 storms.
        for variant in dict.fromkeys([upgrade_image_url(url)]):
            if _VISION_CHECKS_LEFT[0] <= 0:
                return fallback if fallback else (None, 0)
            _VISION_CHECKS_LEFT[0] -= 1
            safe, quota = check_image_safety(variant, anime_name,
                                             subject, require_poster)
            if safe:
                accepted = variant
                break
            if quota:
                # Quota out: stop burning calls; keep any fallback
                # already verified instead of rejecting everything.
                return fallback if fallback else (None, 0)
        if accepted:
            if width >= 600:
                return accepted, width
            fallback = fallback or (accepted, width)
    return fallback if fallback else (None, 0)


def get_best_safe_image(entry, title_en, anime_name: str = "",
                        source_name: str = "", news_type: str = "",
                        subjects=None, event_query: str = "",
                        exclude_hashes=None
                        ) -> tuple[str | None, int]:
    """Picture of this story itself; returns (url, width).

    The bot goes and finds artwork instead of settling: (1) the
    character the story names, verified to belong to this anime;
    (2) the specific season/film entry's poster or key visual;
    (3) the article's own image, only if vision confirms it really
    shows this story; (4) the series poster as last artwork. The
    designed identity cover is only for when every source fails —
    the story itself is never dropped over its picture.
    """
    _VISION_CHECKS_LEFT[0] = _VISION_BUDGET_PER_ITEM
    anime = (anime_name or "").strip() or _clean_anime_query(title_en)
    subjects = [s.strip() for s in (subjects or []) if s and s.strip()]
    if not subjects:
        subjects = _subjects_from_title(title_en)
    movie = (news_type or "").lower() == "movie"
    # A poster/key-visual story must end with the real official
    # poster, verified as such — never any relevant picture passed
    # off as the poster. Detect it from the headline too, since a
    # season announcement can carry the new visual.
    poster_story = (news_type or "").lower() == "poster" or bool(
        re.search(r"\b(key visual|poster|visual)\b|بوستر|ملصق",
                  title_en or "", re.I))
    event_qs = _event_queries(anime, title_en, news_type, event_query)
    event_subject = f'the anime "{event_qs[0] if event_qs else anime}"'
    article_stage = ("article image",
                     lambda: extract_image_candidates(entry),
                     f'the anime "{anime}"' if not subjects else
                     f'the character {subjects[0]} from "{anime}"')
    # Stages: (label, finder, subject, require_poster)
    character_stages = [(
        f"character {c}",
        (lambda c=c: _character_candidates(c, anime)),
        f'the character {c} from the anime "{anime}"', False)
        for c in subjects[:2]]
    event_stage = ("event entry",
                   lambda: _catalogue_candidates(event_qs, movie),
                   event_subject, False) if event_qs else None
    series_stage = ("series poster",
                    lambda: _catalogue_candidates([anime], movie),
                    f'the anime "{anime}"', False)
    stages = []

    if poster_story:
        # 1) The real poster, verified as such: the article's own
        # official image (og:image/RSS) usually IS the announced
        # poster, then the season/film entry, then the series
        # entry. An unconfirmed candidate moves to the next source;
        # nothing is published as "the poster" without the explicit
        # is_poster vision confirmation.
        stages.append(("article poster", article_stage[1],
                       event_subject, True))
        if event_qs:
            stages.append(("event entry poster", event_stage[1],
                           event_subject, True))
        stages.append(("series poster verified", series_stage[1],
                       series_stage[2], True))
        # 2) No poster could be confirmed (or none exists): another
        # picture from the story itself, then the usual chain —
        # named character, season/film entry, series poster — and
        # the designed cover only as the last resort. The story is
        # never dropped over its picture.
        stages.append(("article image", article_stage[1],
                       article_stage[2], False))
        stages += character_stages
        if event_stage:
            stages.append(event_stage)
        stages.append(series_stage)
    else:
        stages += character_stages
        if event_stage:
            stages.append(event_stage)
        # A trailer story's own article image is the news; for
        # trusted sources it outranks catalogue art. Supplementary
        # sources mix in unrelated imagery, so theirs is tried
        # after the catalogues and must pass the relevance check.
        article = (article_stage[0], article_stage[1],
                   article_stage[2], False)
        if (news_type or "").lower() == "trailer" \
                and source_name not in SUPPLEMENTARY_SOURCES:
            stages.insert(0, article)
        else:
            stages.append(article)
        stages.append(series_stage)

    tried_urls: set[str] = set()
    for label, finder, subject, need_poster in stages:
        try:
            candidates = finder()
        except Exception:
            candidates = []
        # Poster stages re-offer the same candidates without the
        # poster requirement; never spend vision quota twice on one URL.
        candidates = [u for u in candidates if u not in tried_urls]
        tried_urls.update(candidates)
        if not candidates:
            continue
        url, width = _first_safe(candidates, anime, subject,
                                 require_poster=need_poster,
                                 exclude_hashes=exclude_hashes)
        if url:
            logger.info("Image for '%s': %s (%s, %dpx).",
                        title_en, label, anime, width)
            return url, width
    logger.info("No relevant image for '%s' (%s); designed cover instead.",
                title_en, anime)
    return None, 0


# --------------------------------------------------------------------------- #
# Article text + AI editorial
# --------------------------------------------------------------------------- #
def fetch_full_article_text(link: str) -> str:
    try:
        r = requests.get(link, timeout=12, headers={"User-Agent": "Mozilla/5.0"})
        soup = BeautifulSoup(r.text, "html.parser")
        paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
        return "\n".join(p for p in paragraphs if len(p) > 40)[:3500]
    except Exception:
        return ""


def analyze_and_write_post(title, summary, recent_history, source_name="",
                           trending=False):
    recent_titles = "\n".join(
        f"- [{h.get('status', '')}] {h.get('title_en', h.get('title_ar', ''))}"
        for h in recent_history[-25:])
    prompt = f"""
You are the editor-in-chief of AniScoop, a beloved Arabic anime news channel
(Telegram + Instagram). Arabic fans follow you for fast, accurate, exciting
news about the anime they love. Decide if this article deserves a post, score
it honestly, and write it beautifully.

Return ONLY a valid JSON object with this exact schema:
{{
  "should_publish": true or false,
  "is_duplicate_of_recent": true or false,
  "duplicate_reason": "short reason if duplicate, else empty",
  "is_urgent": true or false,
  "hype_score": 1 to 10 integer,
  "popularity_score": 1 to 10 integer,
  "news_type": "poster" or "season" or "movie" or "trailer" or "delay" or "cast" or "episode" or "manga" or "award" or "announcement" or "rumor",
  "status": "رسمي" or "إشاعة / غير رسمي" or "تأكيد / تحديث",
  "anime_name": "Official anime/manga name in Latin letters, or empty",
  "image_subjects": ["Latin-letter names of characters this story is specifically about (cast/role/character news), else empty list"],
  "image_event_query": "Exact catalogue title of the specific season/film this story announces (e.g. 'Jujutsu Kaisen 4th Season', 'One Piece Film Red'), else empty",
  "title_ar": "Strong concise Arabic headline (max 90 chars), no brackets, keep the anime name in Latin letters",
  "details": ["3 to 5 very short Arabic fact lines for a details slide"],
  "post_text": "Arabic post 50 to 90 words: one exciting hook sentence, blank line, 2-4 bullet points starting with '• ' with confirmed facts only (date, studio, platform, cast), blank line, one short question that invites comments. No URLs, no hashtags inside."
}}

Scoring honesty:
- hype 9-10: huge franchise season/film/finale announcement fans waited for.
- hype 6-8: popular anime, new season/trailer/visual/date, major cast/staff.
- hype 4-5: standard mid-size anime news. hype 1-3: obscure or minor.
- popularity mirrors how many Arabic fans know and love this title.
- should_publish=false for merch, figures, cafes, rankings, reviews,
  interviews, streaming catalog additions, minor goods/events, non-anime game news
  (unless it is an anime adaptation or a beloved anime franchise), listicles,
  opinion pieces, manga chapter spoilers/leaks, duplicates of the recently
  published list below, and anything without a real news hook. Never put a
  plot spoiler in the headline or post text.
- is_urgent=true ONLY for breaking news fans must know now (surprise season
  or film announcement, major delay, finale/end of a beloved series).
- Duplicate judgement, like a human editor comparing with the recently
  published list below (same anime? same event? same season/film? same
  characters? how recent?): is_duplicate_of_recent=true when this is the
  same story as a recent post, even from another source or phrasing, or
  the same poster reveal repeated. It is NOT a duplicate when a season was
  announced earlier and this reveals its official poster, nor a later
  trailer, premiere date, delay, or cast news about different characters.
- Rumours must be labelled status إشاعة / غير رسمي and written cautiously.
- NEVER invent dates, studios, cast or plot. Omit missing facts silently.
- Write natural, professional Modern Standard Arabic with energy — like the
  best Arabic anime pages. No clickbait that the article does not support.
{ARABIC_TERMS_GLOSSARY}

Source: {source_name}
Currently trending on AniList/MyAnimeList: {"yes" if trending else "no"}
Recently published:
{recent_titles if recent_titles else "No previous news yet."}

New article (English):
Title: {title}
Content: {summary}
"""
    raw = _chat_completion_with_fallback(
        [{"role": "user", "content": prompt}], groq_models=TEXT_MODELS,
        openrouter_models=OPENROUTER_TEXT_MODELS, max_tokens=2000,
        role_label="text")
    data = _extract_json_object(raw)
    # Strict schema: "false" as a string is truthy in Python, and a
    # missing status must never default to official.
    for key in ("should_publish", "is_duplicate_of_recent", "is_urgent"):
        data[key] = data.get(key) is True
    if data.get("news_type") not in (
            "poster", "season", "movie", "trailer", "delay", "cast",
            "episode", "manga", "award", "announcement", "rumor"):
        data["news_type"] = "announcement"
    if data.get("status") not in ("رسمي", "إشاعة / غير رسمي",
                                  "تأكيد / تحديث"):
        data["status"] = "إشاعة / غير رسمي"
    if re.search(r"\b(rumor|rumour|leak|leaked|reportedly|allegedly)\b",
                 title, re.I):
        data["status"] = "إشاعة / غير رسمي"
        if data["news_type"] == "announcement":
            data["news_type"] = "rumor"
    if re.search(r"\bspoilers?\b", title, re.I):
        data["should_publish"] = False
    for key in ("title_ar", "post_text", "anime_name",
                "image_event_query", "duplicate_reason"):
        if not isinstance(data.get(key), str):
            data[key] = ""
    for key in ("details", "image_subjects"):
        value = data.get(key)
        data[key] = [str(x) for x in value if isinstance(x, str)][:6] \
            if isinstance(value, list) else []
    data["title_ar"] = fix_arabic_terms(
        _clean_title_no_brackets(data.get("title_ar") or title))[:140]
    data["post_text"] = fix_arabic_terms(data["post_text"])
    data["details"] = [fix_arabic_terms(d) for d in data["details"]]
    return data


# --------------------------------------------------------------------------- #
# Scoring / dedupe
# --------------------------------------------------------------------------- #
# Same-story window: one announcement must never post twice, even when two
# sources phrase it differently, but genuinely new news about the same anime
# (a later trailer, a delay, a premiere date) must still pass. The semantic
# fingerprint below is anime core + event type + season/year, checked only
# inside this window.
DEDUPE_WINDOW_DAYS = float(os.getenv("NEWS_DEDUPE_WINDOW_DAYS", "21"))

_ORDINAL_WORDS = {
    "first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5,
    "sixth": 6, "seventh": 7, "eighth": 8, "ninth": 9, "tenth": 10,
    "الأول": 1, "الثاني": 2, "الثالث": 3, "الرابع": 4, "الخامس": 5,
    "السادس": 6, "السابع": 7, "الثامن": 8, "التاسع": 9, "العاشر": 10,
}

_EVENT_STOP = {
    "the", "a", "an", "of", "to", "in", "for", "and", "with", "anime",
    "season", "new", "announces", "announced", "announcement", "reveals",
    "revealed", "gets", "get", "returns", "return", "returning", "sequel",
    "trailer", "teaser", "pv", "visual", "poster", "key", "official",
    "confirmed", "confirm", "coming", "premieres", "premiere", "release",
    "date", "delayed", "delay", "cast", "joins", "film", "movie",
    "الموسم", "موسم", "رسميا", "رسميًا", "إعلان", "تأكيد", "عودة",
    "تريلر", "بوستر", "فيلم", "تأجيل", "final", "النهائي", "النهائية",
}


def _title_tokens(title: str) -> set[str]:
    stop = {"the", "a", "an", "of", "to", "in", "for", "and", "anime",
            "season", "new", "announces", "announced", "reveals", "gets"}
    return {t for t in re.findall(r"[a-z0-9]+", (title or "").lower())
            if t not in stop and len(t) > 2}


def _season_number(text: str) -> int | None:
    t = (text or "").lower()
    m = re.search(r"season\s*(\d{1,2})\b", t) or \
        re.search(r"\b(\d{1,2})(?:st|nd|rd|th)\s+season\b", t) or \
        re.search(r"الموسم\s*(\d{1,2})\b", t)
    if m:
        return int(m.group(1))
    for word, num in _ORDINAL_WORDS.items():
        if re.search(rf"\b{re.escape(word)}\s+season\b", t) or \
                f"الموسم {word}" in t:
            return num
    return None


def _is_final_season(text: str) -> bool:
    return bool(re.search(r"final season|الموسم النهائي|الموسم الأخير",
                          (text or "").lower()))


def _event_from_text(text: str) -> str | None:
    """Event kind from one text, or None when it says nothing decisive.

    Order matters: a headline like "Final Season Announced With Teaser
    Visual, Voice Actor and Design" is a season announcement, not a
    trailer or cast story, and "Announced after season 2's finale" in a
    summary must never turn it into a finale story. But an announcement
    without a poster and a later official poster reveal are two
    different stories: a headline whose main event is revealing the
    poster/key visual is a poster story, even for the same season.
    """
    t = f" {(text or '').lower()} "
    if re.search(r"delay|postpon|تأجيل|تأجل", t):
        return "delay"
    poster_word = r"(?:key visual|poster|visual|بوستر|ملصق)"
    if re.search(poster_word + r"[^.]{0,40}\b(?:revealed|unveiled|"
                 r"released|debuts?|shared|dropped)\b", t) or \
            re.search(r"\b(?:reveals?|unveils?|shares?|drops?)\b[^.]{0,40}"
                      + poster_word, t) or \
            re.search(r"كشف[^.]{0,30}(?:بوستر|ملصق)|"
                      r"(?:بوستر|ملصق)[^.]{0,20}رسمي", t):
        return "poster"
    season = _season_number(t)
    announces = bool(re.search(
        r"announc|confirm|gets?\b|returns?\b|returning|sequel|"
        r"إعلان|يعلن|تأكيد|عودة", t))
    # The season itself is the announced object ("Season 3 Announced",
    # "Announces Season 3") versus a detail of a known season
    # ("Season 3 Cast Announced", "Season 3 Premieres in October"):
    # the latter are cast/premiere stories, not a new season
    # announcement, and classifying them as one both duplicates the
    # announcement wave and suppresses genuinely later details.
    season_announced = bool(re.search(
        r"\b(?:season|sequel)\s*(?:announced|confirmed)\b|"
        r"\bannounces?\b[^.]{0,30}\b(?:season|sequel)\b|"
        r"\bgets?\s+(?:a\s+)?(?:new\s+)?(?:\w+\s+)?season\b|"
        r"يعلن[^.]{0,20}الموسم|إعلان الموسم", t))
    if not season_announced:
        if re.search(r"\bcast\b|voice actor|طاقم|مؤدي", t):
            return "cast"
        if re.search(r"premiere|premieres|debut|release date|"
                     r"موعد العرض|تاريخ الإصدار", t):
            return "premiere_date"
    if (_is_final_season(t) or season is not None) and announces:
        return "season_announcement"
    if re.search(r"premiere date|release date|debut date|"
                 r"موعد العرض|تاريخ الإصدار", t):
        return "premiere_date"
    if re.search(r"trailer|teaser trailer|promo(?:tional)? video|\bpv\b|"
                 r"تريلر|إعلان تشويقي", t):
        return "trailer"
    if not announces and re.search(r"key visual|poster|بوستر|ملصق", t):
        # "Final Season Official Poster" with no announcement verb is
        # the poster reveal itself, not the season announcement.
        return "poster"
    if _is_final_season(t) or season is not None:
        return "season_announcement"
    if re.search(r"finale|final episode|ends?\b|ending|النهاية|الأخيرة", t):
        return "finale"
    if re.search(r"\bfilm\b|\bmovie\b|فيلم", t):
        return "movie"
    if re.search(r"visual|poster|بوستر|ملصق", t):
        return "poster"
    if re.search(r"cast|voice actor|joins|طاقم|مؤدي", t):
        return "cast"
    if re.search(r"premiere|premieres|debut", t):
        return "premiere_date"
    return None


def _event_type(text: str, news_type: str = "", title: str = "") -> str:
    """Stable event kind, independent of source phrasing.

    The headline decides; the summary is context only (it routinely
    mentions the previous season's finale, old trailers, cast, ...).
    """
    hint = (news_type or "").lower()
    event = _event_from_text(title) or _event_from_text(text)
    if event:
        return event
    if hint == "season":
        return "season_announcement"
    return hint or "announcement"


def _season_numbers(text: str) -> list[int]:
    t = (text or "").lower()
    nums = [int(m) for m in re.findall(r"season\s*(\d{1,2})\b", t)]
    nums += [int(m) for m in re.findall(r"\b(\d{1,2})(?:st|nd|rd|th)\s+season\b", t)]
    nums += [int(m) for m in re.findall(r"الموسم\s*(\d{1,2})\b", t)]
    for word, num in _ORDINAL_WORDS.items():
        if re.search(rf"\b{re.escape(word)}\s+season\b", t) or \
                f"الموسم {word}" in t:
            nums.append(num)
    return nums


def _season_key(title: str, summary: str = ""):
    """Which season the story is about: a number, "final", or None.

    Headline first, and "final season" anywhere beats a season number
    mentioned as context (e.g. "announced after season 2's finale").
    When a headline names two seasons ("season 3 announced right
    after season 2 ends") the announced one is the higher number;
    taking the first match fingerprinted the finale season and the
    same announcement from another source slipped through as new.
    """
    if _is_final_season(title):
        return "final"
    numbers = _season_numbers(title)
    if numbers:
        return max(numbers)
    if _is_final_season(summary):
        return "final"
    numbers = _season_numbers(summary)
    return max(numbers) if numbers else None


# Alternate titles sources use interchangeably for the same series;
# without unification "Ao no Hako" and "Blue Box" share zero tokens
# and the same announcement posts twice.
_TITLE_ALIASES = {
    "ao no hako": "blue box",
    "shingeki no kyojin": "attack on titan",
    "kimetsu no yaiba": "demon slayer",
    "boku no hero academia": "my hero academia",
    "sousou no frieren": "frieren",
    "kusuriya no hitorigoto": "apothecary diaries",
    "spy x family": "spy family",
    "jjk": "jujutsu kaisen",
    "dan da dan": "dandadan",
}


def _anime_core_tokens(title: str, anime_name: str = "") -> set[str]:
    """Anime identity tokens with event phrasing stripped.

    Union of the AI-extracted name and the headline core, so a story
    filed under a romaji title still matches the same story filed
    under its English title (and vice versa).
    """
    source = f"{anime_name or ''} {title or ''}".strip()
    lowered = source.lower()
    for alias, canonical in _TITLE_ALIASES.items():
        lowered = lowered.replace(alias, canonical)
    source = lowered
    source = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", source)
    source = source.lower().replace("’", "'").replace("'", "")
    tokens = set()
    for tok in re.findall(r"[a-z0-9]+|[\u0600-\u06FF]+", source):
        if tok in _EVENT_STOP or tok in _ORDINAL_WORDS:
            continue
        if re.fullmatch(r"\d{1,2}(st|nd|rd|th)?", tok):
            continue
        if len(tok) > 1:
            tokens.add(tok)
    return tokens


def story_fingerprint(title: str, summary: str = "", anime_name: str = "",
                      news_type: str = "", subjects=None) -> dict:
    # Headline decides event/season/year; summary years are context
    # (previous seasons, manga runs) and differ between sources.
    year_match = re.search(r"\b(20\d{2})\b", title or "")
    core = _anime_core_tokens(title, anime_name)
    event = _event_type(summary, news_type, title)
    season = _season_key(title, summary)
    year = int(year_match.group(1)) if year_match else None
    return {
        "core": sorted(core),
        # Subjects distinguish cast news only; different named
        # characters in a season announcement must not make the same
        # announcement look like two stories.
        "subjects": sorted({str(x).lower() for x in (subjects or []) if x})
        if event == "cast" else [],
        "event": event,
        "season": season,
        "year": year,
        "key": "|".join([" ".join(sorted(core)), event,
                          str(season or ""), str(year or "")]),
    }


def _record_fingerprint(record: dict) -> dict:
    # Recompute from the stored headline so records written by older
    # fingerprint logic (e.g. a final-season story filed as "finale")
    # still match the same story arriving from another source.
    if record.get("title_en") or record.get("title_ar"):
        return story_fingerprint(
            record.get("title_en") or record.get("title_ar") or "",
            record.get("post_body") or "",
            record.get("anime_name") or "",
            record.get("news_type") or "",
            record.get("image_subjects"))
    stored = record.get("story_fingerprint")
    if isinstance(stored, dict) and stored.get("core"):
        return stored
    return story_fingerprint("", record.get("post_body") or "",
                             record.get("anime_name") or "",
                             record.get("news_type") or "")


def _record_counts(record: dict) -> bool:
    """Only stories that actually ran (or are queued) block repeats.

    Skipped, expired or rejected records never published, so another
    source carrying the same story later must not be blocked by them.
    """
    status = str(record.get("status") or "")
    if status.startswith(("تخطي", "تكرار", "منتهي")):
        return False
    if record.get("queue_state") in ("rejected_image", "failed",
                                     "failed_slides"):
        return False
    return True


def _record_time(record: dict) -> datetime | None:
    for key in ("published_at", "tg_published_at", "recorded_at",
                "queued_at"):
        raw = record.get(key)
        if raw:
            try:
                dt = datetime.fromisoformat(str(raw))
                return dt if dt.tzinfo else dt.replace(tzinfo=TIMEZONE)
            except ValueError:
                continue
    return None


# One announcement, many phrasings: a season announcement and a generic
# announcement of the same season are the same story across sources.
# A poster/key-visual reveal is NOT the announcement: announcing a
# season (without a poster) and later revealing its official poster
# are two stories, and both publish. Same poster from two sources is
# still a duplicate via the shared "poster" event kind. A later
# trailer, premiere date or delay is new news too.
_ANNOUNCEMENT_FAMILY = {"season_announcement", "announcement"}


def _events_equivalent(a: str, b: str) -> bool:
    return a == b or (a in _ANNOUNCEMENT_FAMILY
                      and b in _ANNOUNCEMENT_FAMILY)


def _seasons_compatible(a, b) -> bool:
    """Same season, one side unknown, or "final" vs its number.

    Sources phrase the same season as "Final Season" or "Season 3";
    two different numbers are genuinely different seasons.
    """
    if a is None or b is None or a == b:
        return True
    return "final" in (a, b)


def _cores_match(a: dict, b: dict) -> bool:
    core_a, core_b = set(a.get("core") or []), set(b.get("core") or [])
    if not core_a or not core_b:
        return False
    overlap = len(core_a & core_b)
    if min(len(core_a), len(core_b)) == 1:
        return overlap == 1
    return overlap >= 2 and overlap / min(len(core_a), len(core_b)) >= 0.8


# One announcement wave, many detail headlines: within 72 hours the
# same season's announcement/cast/date headlines from different
# sources are the same story with an extra detail, not new news.
# A poster reveal and a full trailer stay distinct milestones.
_OVERLAP_FAMILY = {"season_announcement", "announcement", "cast",
                   "premiere_date"}


def _overlap_duplicate(fp: dict, record_fp: dict, when, now) -> bool:
    if when is None or now - when > timedelta(hours=72):
        return False
    if fp.get("event") not in _OVERLAP_FAMILY or \
            record_fp.get("event") not in _OVERLAP_FAMILY:
        return False
    if fp.get("season") is None or record_fp.get("season") is None or \
            not _seasons_compatible(fp.get("season"),
                                    record_fp.get("season")):
        return False
    year_a, year_b = fp.get("year"), record_fp.get("year")
    if "premiere_date" in (fp.get("event"), record_fp.get("event")):
        # A newly revealed date is real news unless both headlines
        # already carry the same year.
        if not year_a or year_a != year_b:
            return False
    elif year_a and year_b and year_a != year_b:
        return False
    return _cores_match(fp, record_fp)


def _fingerprints_match(a: dict, b: dict) -> bool:
    if not _events_equivalent(a.get("event"), b.get("event")):
        return False
    subj_a = set(a.get("subjects") or [])
    subj_b = set(b.get("subjects") or [])
    if subj_a and subj_b and not (subj_a & subj_b):
        return False  # cast news about different characters is new
    if not _seasons_compatible(a.get("season"), b.get("season")):
        return False
    core_a, core_b = set(a.get("core") or []), set(b.get("core") or [])
    if not core_a or not core_b:
        return False
    overlap = len(core_a & core_b)
    containment = overlap / min(len(core_a), len(core_b))
    # Same anime + same event core: phrasing-proof. One-token titles
    # (Frieren, Berserk) match on that single distinctive token.
    if min(len(core_a), len(core_b)) == 1:
        return overlap == 1
    return overlap >= 2 and containment >= 0.8


def is_duplicate_story(title: str, records: list[dict], summary: str = "",
                       anime_name: str = "", news_type: str = "",
                       now: datetime | None = None, subjects=None) -> bool:
    """True when this story already queued/published inside the window.

    Legacy records without timestamps are treated as recent (they come from
    the bounded history tail), so old state still protects against repeats.
    """
    now = now or now_local()
    fp = story_fingerprint(title, summary, anime_name, news_type, subjects)
    tokens = _title_tokens(title)
    for record in records:
        if not _record_counts(record):
            continue
        when = _record_time(record)
        if when and now - when > timedelta(days=DEDUPE_WINDOW_DAYS):
            continue
        record_fp = _record_fingerprint(record)
        if _fingerprints_match(fp, record_fp):
            return True
        if _overlap_duplicate(fp, record_fp, when, now):
            return True
        if not _events_equivalent(fp.get("event"), record_fp.get("event")):
            continue  # different event about same anime is new news
        if not _seasons_compatible(fp.get("season"),
                                   record_fp.get("season")):
            continue  # e.g. season 4 after season 3 is new news
        subj_a = set(fp.get("subjects") or [])
        subj_b = set(record_fp.get("subjects") or [])
        if subj_a and subj_b and not (subj_a & subj_b):
            continue  # different characters: new news
        # Fallback: strong headline similarity inside the same window.
        other = _title_tokens(record.get("title_en")
                              or record.get("title_ar") or "")
        if len(tokens) >= 3 and len(other) >= 3 and \
                len(tokens & other) / len(tokens | other) >= 0.55:
            return True
    return False


def _is_duplicate_story(title: str, known_titles: list[str]) -> bool:
    return is_duplicate_story(
        title, [{"title_en": t} for t in known_titles])


# Same picture, second post = duplicate, whatever the wording. The
# poster actually used is fingerprinted with perceptual hashes of the
# full image and its likely crops (center/top/bottom squares, center
# bands), so a resized or landscape-cropped copy of the same poster
# still matches. An announcement without the poster, followed by the
# official poster reveal, stays two stories; the same poster twice
# is blocked.
def _dhash(img) -> str:
    gray = img.convert("L").resize((17, 16))
    px = list(gray.getdata())
    bits = 0
    for row in range(16):
        for col in range(16):
            bits = (bits << 1) | (px[row * 17 + col]
                                   > px[row * 17 + col + 1])
    return f"{bits:064x}"


def image_hashes(source) -> list[str]:
    """Perceptual hashes of an image URL/path/PIL image and its crops."""
    img = source if hasattr(source, "convert") else load_image(source)
    if img is None:
        return []
    img = img.convert("RGB")
    # Near-solid images all hash to ~zero bits and would falsely
    # match each other; they carry no identity worth deduping.
    gray_small = img.convert("L").resize((32, 32))
    px = list(gray_small.getdata())
    mean = sum(px) / len(px)
    if (sum((p - mean) ** 2 for p in px) / len(px)) ** 0.5 < 8:
        return []
    w, h = img.size
    variants = [img]
    side = min(w, h)
    variants.append(img.crop(((w - side) // 2, (h - side) // 2,
                              (w + side) // 2, (h + side) // 2)))
    variants.append(img.crop(((w - side) // 2, 0, (w + side) // 2, side)))
    variants.append(img.crop(((w - side) // 2, h - side,
                              (w + side) // 2, h)))
    band_h = min(h, max(1, int(w * 9 / 16)))
    variants.append(img.crop((0, (h - band_h) // 2, w, (h + band_h) // 2)))
    band_w = min(w, max(1, int(h * 9 / 16)))
    variants.append(img.crop(((w - band_w) // 2, 0, (w + band_w) // 2, h)))
    variants.append(img.transpose(0))  # mirrored copy of the same poster
    return sorted({_dhash(v) for v in variants})


def _hashes_match(a: list[str], b: list[str]) -> bool:
    for ha in a or []:
        for hb in b or []:
            try:
                distance = bin(int(ha, 16) ^ int(hb, 16)).count("1")
            except (TypeError, ValueError):
                continue
            if distance <= 20:  # <= ~8% of 256 bits: same picture/crop
                return True
    return False


def image_already_used(hashes: list[str], records: list[dict],
                       now: datetime | None = None) -> bool:
    """True when this picture already ran in a recent queued/posted item."""
    if not hashes:
        return False
    now = now or now_local()
    for record in records:
        if not _record_counts(record):
            continue
        when = _record_time(record)
        if when and now - when > timedelta(days=DEDUPE_WINDOW_DAYS):
            continue
        if _hashes_match(hashes, record.get("image_hashes") or []):
            return True
    return False


def _used_image_hashes(records, exclude=None) -> list:
    """Hashes of images used inside the dedupe window only.

    Passing every hash in the last 600 records with no timestamp
    banned a picture forever; the 21-day window must apply at
    selection time too, not only in image_already_used.
    """
    now = now_local()
    out = []
    for rec in records:
        if exclude is not None and rec is exclude:
            continue
        if not _record_counts(rec):
            continue
        when = _record_time(rec)
        if when and now - when > timedelta(days=DEDUPE_WINDOW_DAYS):
            continue
        out.extend(rec.get("image_hashes") or [])
    return out


def _pre_score(title: str, summary: str, trending: set[str]) -> float:
    text = f"{title} {summary}"
    score = 0.0
    if matched_popular_anime(text):
        score += 3.0
    if _matches_trending(title, trending):
        score += 3.0
    if HIGH_VALUE_RE.search(title):
        score += 2.0
    if LOW_VALUE_RE.search(title):
        score -= 6.0
    return score


def _entry_published(entry) -> datetime | None:
    parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not parsed:
        return None
    return datetime(*parsed[:6], tzinfo=timezone.utc).astimezone(TIMEZONE)


def gather_candidates(known_links: set[str]) -> list[dict[str, Any]]:
    trending = fetch_trending_titles()
    candidates = []
    sources_ok = 0
    for source in RSS_SOURCES:
        try:
            resp = requests.get(source["url"], timeout=20, headers={
                "User-Agent": "Mozilla/5.0 (AniScoop RSS reader)"})
            resp.raise_for_status()
            feed = feedparser.parse(resp.content)
            sources_ok += 1
            if getattr(feed, "bozo", False) and not feed.entries:
                logger.warning("Feed unreadable: %s", source["name"])
                continue
            for entry in feed.entries[:source["scan"]]:  # newest first
                link = entry.get("link", "")
                title = (entry.get("title", "") or "").strip()
                if not link or not title or link in known_links:
                    continue
                published = _entry_published(entry)
                # Fresh state (first run, empty history/queue): only very
                # recent news, so nothing already posted before a state
                # reset is ever re-published in a burst.
                max_age_h = 72 if known_links else 18
                if published and now_local() - published > timedelta(hours=max_age_h):
                    continue
                summary = BeautifulSoup(entry.get("summary", "") or "",
                                        "html.parser").get_text(" ")[:800]
                candidates.append({
                    "entry": entry, "link": link, "title_en": title,
                    "summary": summary, "source": source["name"],
                    "source_weight": source["weight"],
                    "published_at": published.isoformat() if published else None,
                    "pre_score": _pre_score(title, summary, trending),
                    "trending": _matches_trending(title, trending),
                })
        except Exception as e:
            logger.error("Feed error (%s): %s", source["name"], e)
    if sources_ok == 0:
        logger.error("All RSS sources failed this run")
        _alert_admin_sync("⚠️ AniScoop: كل مصادر RSS فشلت في هذا "
                          "التشغيل، ما كانش جمع أخبار.")
    def _freshness(c):
        if not c.get("published_at"):
            return 0.0
        age_h = (now_local() - datetime.fromisoformat(
            c["published_at"])).total_seconds() / 3600
        return 2.0 if age_h <= 6 else (1.0 if age_h <= 24 else -1.5)
    candidates.sort(key=lambda c: (c["pre_score"] + c["source_weight"]
                                   + _freshness(c)), reverse=True)
    return candidates


def collect_news_to_queue(dry_run: bool = False) -> None:
    history, queue = load_history(), load_queue()
    known_links = {i.get("link") for i in history + queue}
    known_records = history[-600:] + queue
    candidates = gather_candidates(known_links)
    logger.info("Candidates gathered: %d", len(candidates))

    if dry_run:
        for c in candidates[:20]:
            logger.info("[dry] pre=%.1f src=%s trending=%s | %s",
                        c["pre_score"], c["source"], c["trending"], c["title_en"])
        return

    analyses = 0
    for cand in candidates:
        if analyses >= MAX_AI_ANALYSES_PER_RUN or len(queue) >= QUEUE_MAX:
            break
        title, link = cand["title_en"], cand["link"]
        if is_duplicate_story(title, known_records, cand.get("summary", "")):
            history.append({"link": link, "title_en": title,
                            "story_fingerprint": story_fingerprint(
                                title, cand.get("summary", "")),
                            "recorded_at": now_local().isoformat(),
                            "status": "تخطي - خبر مكرر"})
            known_links.add(link)
            save_history(history)
            continue
        if cand["pre_score"] <= -3:
            history.append({"link": link, "title_en": title,
                            "status": "تخطي - محتوى جانبي"})
            known_links.add(link)
            save_history(history)
            continue

        full_text = fetch_full_article_text(link)
        content = full_text if len(full_text) > len(cand["summary"]) else cand["summary"]
        if len(content.strip()) < 60:
            continue
        analyses += 1
        try:
            ai = analyze_and_write_post(title, content, history,
                                        cand["source"], cand["trending"])
        except Exception as e:
            if _is_rate_limit_error(e):
                logger.warning("AI rate limit; stopping collection this run.")
                return
            logger.warning("Analysis failed for '%s': %s", title, e)
            continue

        if ai.get("is_duplicate_of_recent"):
            history.append({"link": link, "title_en": title,
                            "status": "تخطي - خبر مكرر",
                            "recorded_at": now_local().isoformat()})
            known_links.add(link)
            save_history(history)
            logger.info("AI duplicate verdict (%s): %s",
                        ai.get("duplicate_reason", ""), title)
            continue
        if not ai.get("should_publish", False):
            history.append({"link": link, "title_en": title, "status": "تخطي"})
            known_links.add(link)
            save_history(history)
            continue

        def _score(key, default=5):
            try:
                return max(1, min(10, int(ai.get(key, default))))
            except (TypeError, ValueError):
                return default

        # Semantic re-check with the AI-extracted anime name/event: catches
        # the same announcement phrased differently by another source.
        if is_duplicate_story(title, known_records, content,
                              ai.get("anime_name", ""),
                              ai.get("news_type", ""),
                              subjects=ai.get("image_subjects")):
            history.append({"link": link, "title_en": title,
                            "anime_name": ai.get("anime_name", ""),
            "story_fingerprint": story_fingerprint(
                title, content, ai.get("anime_name", ""),
                ai.get("news_type", "")),
                            "news_type": ai.get("news_type", ""),
                            "story_fingerprint": story_fingerprint(
                                title, content, ai.get("anime_name", ""),
                                ai.get("news_type", "")),
                            "recorded_at": now_local().isoformat(),
                            "status": "تخطي - خبر مكرر"})
            known_links.add(link)
            save_history(history)
            continue

        hype, popularity = _score("hype_score"), _score("popularity_score")
        is_urgent = bool(ai.get("is_urgent", False))
        age_hours = 24.0
        if cand["published_at"]:
            age_hours = max(0.0, (now_local() - datetime.fromisoformat(
                cand["published_at"])).total_seconds() / 3600)
        freshness = 1.5 if age_hours <= 6 else (0.5 if age_hours <= 24 else -1.0)
        final_score = round(hype + popularity * 0.6 + cand["pre_score"]
                            + cand["source_weight"] + freshness, 2)

        if final_score < RESERVE_FINAL_SCORE and not is_urgent:
            history.append({"link": link, "title_en": title,
                            "status": f"تخطي - أولوية منخفضة ({final_score})"})
            known_links.add(link)
            save_history(history)
            continue

        used_hashes = _used_image_hashes(known_records)
        image_url, image_width = get_best_safe_image(
            cand["entry"], title, ai.get("anime_name", ""), cand["source"],
            ai.get("news_type", ""), ai.get("image_subjects"),
            ai.get("image_event_query", ""), exclude_hashes=used_hashes)
        # No trustworthy relevant image is not a reason to drop the
        # news: the carousel falls back to a designed identity cover
        # (still >= 2 slides) rather than an unrelated picture.
        img_hashes = image_hashes(image_url) if image_url else []
        if image_already_used(img_hashes, known_records):
            event = story_fingerprint(
                title, content, ai.get("anime_name", ""),
                ai.get("news_type", ""))["event"]
            if event == "poster":
                # Same poster reveal again: the post itself is the dup.
                history.append({"link": link, "title_en": title,
                                "status": "تكرار - نفس الصورة",
                                "recorded_at": now_local().isoformat()})
                known_links.add(link)
                save_history(history)
                logger.info("Skipped duplicate poster: %s", title)
                continue
            # New story, recycled picture: find a different relevant
            # picture instead of publishing text-only slides.
            logger.info("Duplicate image; searching alternate: %s", title)
            used = _used_image_hashes(known_records)
            image_url, image_width = get_best_safe_image(
                cand["entry"], title, ai.get("anime_name", ""),
                cand["source"], ai.get("news_type", ""),
                ai.get("image_subjects"), ai.get("image_event_query", ""),
                exclude_hashes=used + img_hashes)
            img_hashes = image_hashes(image_url) if image_url else []

        tier = "regular" if (final_score >= MIN_FINAL_SCORE or is_urgent) else "reserve"
        queue.append({
            "link": link, "title_en": title,
            "title_ar": _clean_title_no_brackets(ai.get("title_ar", title)),
            "status": ai.get("status", "رسمي"),
            "news_type": ai.get("news_type", "announcement"),
            "anime_name": ai.get("anime_name", ""),
            "story_fingerprint": story_fingerprint(
                title, content, ai.get("anime_name", ""),
                ai.get("news_type", ""), ai.get("image_subjects")),
            "image_subjects": ai.get("image_subjects") or [],
            "post_body": ai.get("post_text", ""),
            "details": ai.get("details") or [],
            "source": cand["source"],
            "image_url": image_url, "image_width": image_width,
            "image_event_query": ai.get("image_event_query", ""),
            "entry_images": extract_image_candidates(cand["entry"]),
            "image_hashes": img_hashes,
            "image_verified": bool(image_url),
            "is_urgent": is_urgent, "hype_score": hype,
            "popularity_score": popularity, "final_score": final_score,
            "tier": tier, "queue_state": "pending",
            "retries": 0, "ig_retries": 0,
            "tg_published": False, "tg_published_at": None,
            "published_at": cand.get("published_at"),
            "queued_at": now_local().isoformat(),
        })
        known_links.add(link)
        known_records.append(queue[-1])
        save_queue(queue)
        logger.info("Queued [%s score=%.1f hype=%d] %s",
                    tier, final_score, hype, title)


# --------------------------------------------------------------------------- #
# Captions
# --------------------------------------------------------------------------- #
_TYPE_ICONS = {"breaking": "🚨", "urgent": "🚨", "rumor": "👀", "delay": "⏳",
               "movie": "🎬", "trailer": "🎬", "season": "🔥", "poster": "🖼️",
               "manga": "📖", "award": "🏆", "cast": "🎙️", "episode": "📺"}



def build_captions(item: dict) -> tuple[str, str]:
    """(telegram_html, plain) captions."""
    title = fix_arabic_terms(
        _clean_title_no_brackets(item.get("title_ar") or item.get("title_en", "")))
    title = re.sub(r"#[^\s#]+|https?://\S+", "", title).strip()
    icon = _TYPE_ICONS.get(item.get("news_type", ""), "🔥")
    if item.get("is_urgent"):
        icon = "🚨"
    elif "إشاعة" in str(item.get("status", "")):
        icon = "👀"
    body = fix_arabic_terms(re.sub(r"#[^\s#]+", "", item.get("post_body") or ""))
    body = re.sub(r"https?://\S+|www\.\S+", "", body)
    body = body.replace("**", "").replace("__", "")
    body = re.sub(r"[ \t]{2,}", " ", body).strip()
    source_line = f"المصدر: {item['source']}" if item.get("source") else ""
    plain_parts = [f"{icon} {title}", body]
    if source_line:
        plain_parts.append(source_line)
    # Gentle Telegram invitation (Instagram only): the full trailers,
    # episode calendar and posters live there. Wording rotates by title
    # so it never reads like copy-paste spam.
    ctas = [
        "📺 التريلرات الكاملة مترجمة وجدول الحلقات في Telegram — الرابط في البايو",
        "🐾 باش ما يفوتك حتى خبر: تابعنا في Telegram، الرابط في البايو",
        "📺 البوسترات بجودة كاملة وتنبيهات الحلقات في Telegram — الرابط في البايو",
    ]
    plain_parts.append(ctas[sum(title.encode()) % len(ctas)])
    plain = "\n\n".join(p for p in plain_parts if p)[:2200]
    html_parts = [f"{icon} <b>{html.escape(title)}</b>", html.escape(body)]
    if source_line:
        html_parts.append(html.escape(source_line))
    return "\n\n".join(p for p in html_parts if p), plain


def _build_news_payload_for_slides(item: dict) -> dict:
    meta_bits = [b for b in (item.get("status", ""), item.get("source", "")) if b]
    return {
        "type": "breaking" if item.get("is_urgent") else item.get("news_type", "announcement"),
        "title": fix_arabic_terms(_clean_title_no_brackets(
            item.get("title_ar") or item.get("title_en") or "خبر أنمي")),
        "meta": fix_arabic_terms(" • ".join(meta_bits)),
        "image": item.get("image_url"),
        # Old queue items predate the terminology fix: clean slide text
        # at render time too, not only when the AI first writes it.
        "details": [fix_arabic_terms(str(x)) for x in (item.get("details") or [])],
        "is_breaking": bool(item.get("is_urgent", False)),
        "is_popular": is_high_priority_news(item),
    }


def _slide_dir(item: dict) -> Path:
    digest = hashlib.sha1((item.get("link") or item.get("title_en", "")).encode()).hexdigest()[:12]
    return SLIDES_WORK_DIR / "ig" / digest


# --------------------------------------------------------------------------- #
# Slide hosting for Instagram (Meta must fetch public JPEG URLs)
# --------------------------------------------------------------------------- #
def _host_via_cloudinary(slide_paths: list[Path]) -> list[str] | None:
    cloud = os.getenv("CLOUDINARY_CLOUD_NAME", "")
    api_key = os.getenv("CLOUDINARY_API_KEY", "")
    api_secret = os.getenv("CLOUDINARY_API_SECRET", "")
    if not (cloud and api_key and api_secret):
        return None
    urls = []
    try:
        for path in slide_paths:
            timestamp = str(int(time.time()))
            folder = "aniscoop"
            signature = hashlib.sha1(
                f"folder={folder}&timestamp={timestamp}{api_secret}".encode()
            ).hexdigest()
            with open(path, "rb") as fh:
                r = requests.post(
                    f"https://api.cloudinary.com/v1_1/{cloud}/image/upload",
                    data={"api_key": api_key, "timestamp": timestamp,
                          "folder": folder, "signature": signature},
                    files={"file": fh}, timeout=60)
            url = r.json().get("secure_url")
            if not url:
                logger.warning("Cloudinary upload failed: %s", r.text[:200])
                return None
            urls.append(url)
        return urls
    except Exception as e:
        logger.warning("Cloudinary hosting failed: %s", e)
        return None


def _upload_temp_host(slide_paths: list[Path], endpoint: str,
                      extra: dict) -> list[str] | None:
    """Upload JPEG slides to a no-account temporary host (Catbox family).

    Slides are public by design (they are about to be posted on Instagram),
    but they must never be committed to the GitHub repository.
    """
    urls = []
    try:
        for path in slide_paths:
            with open(path, "rb") as fh:
                r = requests.post(
                    endpoint,
                    data={"reqtype": "fileupload", **extra},
                    files={"fileToUpload": (path.name, fh, "image/jpeg")},
                    timeout=45,
                    headers={"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/131.0 Safari/537.36")})
            url = (r.text or "").strip()
            if r.status_code != 200 or not url.startswith("https://"):
                logger.warning("Temp host upload failed (%s): %s",
                               endpoint.split("/")[2], url[:160])
                return None
            urls.append(url)
        return urls
    except Exception as e:
        logger.warning("Temp host upload failed (%s): %s",
                       endpoint.split("/")[2], e)
        return None


def _host_via_litterbox(slide_paths: list[Path]) -> list[str] | None:
    # Temporary hosting, auto-deleted after 72h; Meta fetches within minutes.
    return _upload_temp_host(
        slide_paths,
        "https://litterbox.catbox.moe/resources/internals/api.php",
        {"time": "72h"})


def _host_via_catbox(slide_paths: list[Path]) -> list[str] | None:
    return _upload_temp_host(
        slide_paths, "https://catbox.moe/user/api.php", {})


def _host_via_uguu(slide_paths: list[Path]) -> list[str] | None:
    """Uguu temporary hosting (files auto-delete after a few hours)."""
    urls = []
    try:
        for path in slide_paths:
            with open(path, "rb") as fh:
                r = requests.post(
                    "https://uguu.se/upload?output=text",
                    files={"files[]": (path.name, fh, "image/jpeg")},
                    timeout=45, headers={"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/131.0 Safari/537.36")})
            url = (r.text or "").strip().splitlines()[-1].strip() if r.text else ""
            if r.status_code != 200 or not url.startswith("https://"):
                logger.warning("Uguu upload failed: %s", url[:160])
                return None
            urls.append(url)
        return urls
    except Exception as e:
        logger.warning("Uguu upload failed: %s", e)
        return None


def _host_via_tmpfiles(slide_paths: list[Path]) -> list[str] | None:
    """tmpfiles.org temporary hosting; resolves the signed direct link."""
    urls = []
    try:
        for path in slide_paths:
            with open(path, "rb") as fh:
                r = requests.post(
                    "https://tmpfiles.org/api/v1/upload",
                    data={"expire": "21600"},
                    files={"file": (path.name, fh, "image/jpeg")},
                    timeout=45, headers={"User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                                   "Chrome/131.0 Safari/537.36")})
            page = ((r.json() or {}).get("data") or {}).get("url", "")
            if not page:
                logger.warning("tmpfiles upload failed: %s", r.text[:160])
                return None
            page = page.replace("http://", "https://", 1)
            direct = None
            try:
                html_page = requests.get(page, timeout=30).text
                m = re.search(r"https://tmpfiles\.org/dl/[^\"\'<> ]+", html_page)
                if m:
                    direct = m.group(0)
            except Exception:
                pass
            urls.append(direct or page.replace("tmpfiles.org/",
                                               "tmpfiles.org/dl/", 1))
        return urls
    except Exception as e:
        logger.warning("tmpfiles upload failed: %s", e)
        return None


def _verify_public_jpegs(urls: list[str] | None) -> list[str] | None:
    if not urls or len(urls) < 2:
        return None
    deadline = time.time() + 45
    while time.time() < deadline and not all(
            is_public_image_ready(u) for u in urls):
        time.sleep(4)
    if all(is_public_image_ready(u) for u in urls):
        return urls
    logger.warning("Hosted slide URLs not reachable as JPEG in time.")
    return None


def host_slides_named(slide_paths: list[Path],
                      exclude: set[str] | None = None,
                      ) -> tuple[list[str] | None, str]:
    """Public JPEG URLs + host name, hosted OUTSIDE the GitHub repo.

    Temporary hosts are unreliable from CI IPs (Catbox/Litterbox answer
    "Invalid uploader", Uguu DNS fails, tmpfiles rate-limits), so every
    host gets two attempts and the caller can ask for a *different*
    host when Meta itself cannot fetch the first one's URLs.
    """
    exclude = exclude or set()
    if "Cloudinary" not in exclude:
        urls = _verify_public_jpegs(_host_via_cloudinary(slide_paths))
        if urls:
            return urls, "Cloudinary"
    if PUBLIC_MEDIA_BASE_URL and "public-base" not in exclude:
        rel_urls = [f"{PUBLIC_MEDIA_BASE_URL}/"
                    f"{path.relative_to(BASE_DIR).as_posix()}"
                    for path in slide_paths]
        urls = _verify_public_jpegs(rel_urls)
        if urls:
            return urls, "public-base"
        logger.warning("PUBLIC_MEDIA_BASE_URL slides not reachable; "
                       "falling back to temporary hosting.")
    # tmpfiles first: it is the only temp host that has actually
    # accepted uploads from GitHub Actions runners so far.
    for name, host in (("tmpfiles", _host_via_tmpfiles),
                       ("Litterbox", _host_via_litterbox),
                       ("Uguu", _host_via_uguu),
                       ("Catbox", _host_via_catbox)):
        if name in exclude:
            continue
        for attempt in (1, 2):
            urls = _verify_public_jpegs(host(slide_paths))
            if urls:
                logger.info("Slides hosted temporarily on %s "
                            "(attempt %d).", name, attempt)
                return urls, name
            logger.warning("Slide host %s attempt %d failed.",
                           name, attempt)
            time.sleep(3)
    return None, ""


def host_slides(slide_paths: list[Path]) -> list[str] | None:
    urls, _name = host_slides_named(slide_paths)
    return urls


# --------------------------------------------------------------------------- #
# Instagram carousel (never a single undesigned image)
# --------------------------------------------------------------------------- #
def _ig_wait_container(creation_id: str, timeout_s: int = 180) -> tuple[bool, str]:
    deadline = time.time() + timeout_s
    last = "unknown"
    while time.time() < deadline:
        try:
            r = requests.get(
                f"https://graph.facebook.com/{IG_API_VERSION}/{creation_id}",
                params={"fields": "status_code,status",
                        "access_token": IG_ACCESS_TOKEN}, timeout=20).json()
            code = r.get("status_code")
            last = str(r.get("status") or code or r)
            if code in ("FINISHED", "PUBLISHED"):
                return True, ""
            if code in ("ERROR", "EXPIRED"):
                return False, last
        except Exception as e:
            last = str(e)
        time.sleep(5)
    return False, f"container not ready after {timeout_s}s ({last})"


def _format_ig_error(payload: Any) -> str:
    if isinstance(payload, dict):
        err = payload.get("error") if isinstance(payload.get("error"), dict) else payload
        parts = [f"message={err.get('message') or payload}"]
        for key in ("code", "error_subcode", "fbtrace_id"):
            if err.get(key) is not None:
                parts.append(f"{key}={err[key]}")
        return " | ".join(parts)
    return str(payload)


def _is_ig_access_blocked(reason: str) -> bool:
    low = reason.lower()
    return "api access blocked" in low or "5258005" in low


def _ig_preflight() -> str:
    """Check token/account/quota before hosting anything.

    Returns "" when publishing may proceed, else the exact Meta error
    (expired token, API access blocked, quota exhausted, ...), so the
    admin alert names the real cause instead of a hosting guess.
    """
    try:
        r = requests.get(
            f"https://graph.facebook.com/{IG_API_VERSION}/{IG_USER_ID}",
            params={"fields": "id,username",
                    "access_token": IG_ACCESS_TOKEN}, timeout=20).json()
        if "error" in r:
            return f"preflight: {_format_ig_error(r)}"
        logger.info("Instagram preflight OK for @%s.",
                    r.get("username", "?"))
        q = requests.get(
            f"https://graph.facebook.com/{IG_API_VERSION}/{IG_USER_ID}"
            "/content_publishing_limit",
            params={"fields": "quota_usage,config",
                    "access_token": IG_ACCESS_TOKEN}, timeout=20).json()
        data = (q.get("data") or [{}])[0]
        usage = data.get("quota_usage")
        total = (data.get("config") or {}).get("quota_total")
        if usage is not None:
            logger.info("Instagram publishing quota: %s/%s used.",
                        usage, total)
            if total and usage >= total:
                return (f"preflight: publishing quota exhausted "
                        f"({usage}/{total})")
    except Exception as e:
        logger.warning("Instagram preflight check failed (%s); "
                       "continuing anyway.", e)
    return ""


def publish_to_instagram_carousel(slide_paths: list[Path], caption: str):
    """Publish the designed carousel. Returns (ok, reason, blocked)."""
    if not (IG_USER_ID and IG_ACCESS_TOKEN):
        return False, "IG_USER_ID or IG_ACCESS_TOKEN missing", False
    if len(slide_paths) < 2:
        return False, "carousel needs at least two slides", False
    preflight = _ig_preflight()
    if preflight:
        return False, preflight, _is_ig_access_blocked(preflight)

    create_url = f"https://graph.facebook.com/{IG_API_VERSION}/{IG_USER_ID}/media"
    last_reason = "unknown error"
    tried_hosts: set[str] = set()
    for attempt in range(1, 4):
        # Fresh URLs on a *different* host per attempt: retrying the
        # same URLs Meta just failed to fetch never helps.
        urls, host_name = host_slides_named(slide_paths,
                                            exclude=tried_hosts)
        if not urls or len(urls) < 2:
            return False, ("slide hosting unavailable (all external "
                           "hosts failed) — refusing single-image "
                           "fallback"), False
        tried_hosts.add(host_name)
        logger.info("Instagram attempt %d with slides on %s.",
                    attempt, host_name)
        try:
            children_ids = []
            for img_url in urls[:10]:
                rc = requests.post(create_url, data={
                    "image_url": img_url, "is_carousel_item": "true",
                    "access_token": IG_ACCESS_TOKEN}, timeout=60).json()
                cid = rc.get("id")
                if not cid:
                    last_reason = _format_ig_error(rc)
                    children_ids = []
                    break
                ok, reason = _ig_wait_container(cid)
                if not ok:
                    last_reason = f"carousel child failed: {reason}"
                    children_ids = []
                    break
                children_ids.append(cid)
            if len(children_ids) < 2:
                if _is_ig_access_blocked(last_reason):
                    return False, last_reason, True
                time.sleep(5)
                continue

            r1 = requests.post(create_url, data={
                "media_type": "CAROUSEL",
                "children": ",".join(children_ids),
                "caption": caption[:2200],
                "access_token": IG_ACCESS_TOKEN}, timeout=60).json()
            creation_id = r1.get("id")
            if not creation_id:
                last_reason = _format_ig_error(r1)
                if _is_ig_access_blocked(last_reason):
                    return False, last_reason, True
                time.sleep(5)
                continue
            ok, reason = _ig_wait_container(creation_id)
            if not ok:
                last_reason = f"carousel container failed: {reason}"
                time.sleep(5)
                continue

            for _ in range(3):  # publish may need a moment after FINISHED
                try:
                    r2 = requests.post(
                        f"https://graph.facebook.com/{IG_API_VERSION}/{IG_USER_ID}/media_publish",
                        data={"creation_id": creation_id,
                              "access_token": IG_ACCESS_TOKEN}, timeout=60).json()
                except Exception as e:
                    # The publish may have landed while the response
                    # was lost: uncertain, never publish again.
                    return False, (f"uncertain: media_publish response "
                                   f"lost ({_sanitize_error(e)})"), False
                if "id" in r2:
                    return True, "", False
                last_reason = _format_ig_error(r2)
                if _is_ig_access_blocked(last_reason):
                    return False, last_reason, True
                time.sleep(10)
        except Exception as e:
            last_reason = _sanitize_error(e)
        time.sleep(5)
    return False, last_reason, _is_ig_access_blocked(last_reason)


async def _notify_admin_ig_error(bot: Bot, title_ar: str, reason: str):
    reason = _sanitize_error(reason)
    uncertain_note = ("\n\n⚠️ النتيجة غير مؤكدة: تحققي أولًا هل ظهر "
                      "المنشور في Instagram قبل النشر اليدوي."
                      if str(reason).startswith("uncertain") else "")
    if not ADMIN_CHAT_ID:
        return
    try:
        await bot.send_message(
            chat_id=ADMIN_CHAT_ID,
            text=("⚠️ فشل نشر إنستغرام — يحتاج نشرًا يدويًا (AniScoop)\n\n"
                  f"النوع: منشور خبر (كاروسيل)\nالعنوان: {title_ar}\n"
                  f"السبب: {str(reason)[:300]}\n\n"
                  "تم النشر على تيليغرام، ولن يُعاد النشر تلقائيًا في "
                  "الدورة القادمة. انشريه يدويًا من قناة تيليغرام."
                  + uncertain_note))
    except Exception as e:
        logger.warning("Failed to send IG error alert to admin: %s", e)


# --------------------------------------------------------------------------- #
# Telegram + queue processing
# --------------------------------------------------------------------------- #
async def _send_telegram_slides(bot: Bot, chat_id: str, slide_paths: list[Path],
                                caption_html: str):
    media_group, handles = [], []
    try:
        # Caption always rides inside the album: a second message
        # failing after the album landed used to re-send the album.
        caption_html = caption_html[:1024]
        for idx, path in enumerate(slide_paths[:10]):
            fh = open(path, "rb")
            handles.append(fh)
            if idx == 0:
                media_group.append(InputMediaPhoto(
                    media=fh, caption=caption_html, parse_mode="HTML"))
            else:
                media_group.append(InputMediaPhoto(media=fh))
        sent = await bot.send_media_group(chat_id=chat_id, media=media_group)
        return [m.message_id for m in sent]
    finally:
        for fh in handles:
            fh.close()


def _finalize_item(queue, history, item, ig_published, published_at,
                   ig_error="", ig_status=None):
    if item in queue:
        queue.remove(item)
    history.append({
        "link": item.get("link"), "title_en": item.get("title_en"),
        "title_ar": item.get("title_ar"), "status": item.get("status"),
        "news_type": item.get("news_type"),
        "anime_name": item.get("anime_name", ""),
        "image_subjects": item.get("image_subjects") or [],
        "story_fingerprint": item.get("story_fingerprint") or
        story_fingerprint(item.get("title_en", ""), item.get("post_body", ""),
                          item.get("anime_name", ""),
                          item.get("news_type", "")),
        "recorded_at": now_local().isoformat(),
        "is_urgent": item.get("is_urgent", False),
        "hype_score": item.get("hype_score", 5),
        "final_score": item.get("final_score"),
        "source": item.get("source"), "media_mode": "carousel",
        "image_fallback_designed": bool(item.get("image_fallback_designed")),
        "image_url": item.get("image_url"),
        "image_hashes": item.get("image_hashes") or
        (image_hashes(item["image_url"]) if item.get("image_url") else []),
        "tg_published": True, "ig_published": bool(ig_published),
        "ig_status": ig_status or ("published" if ig_published
                                   else "ig_failed_manual"),
        "ig_error": ig_error, "published_at": published_at,
    })
    save_queue(queue)
    save_history(history)


def _published_times(history, queue) -> list[datetime]:
    times = []
    for record in history + queue:
        raw = record.get("published_at") or record.get("tg_published_at")
        if record.get("tg_published") and raw:
            try:
                dt = datetime.fromisoformat(raw)
                times.append(dt if dt.tzinfo else dt.replace(tzinfo=TIMEZONE))
            except ValueError:
                pass
    return sorted(times)


def _can_publish(item, history, queue) -> tuple[bool, str]:
    now = now_local()
    times = _published_times(history, queue)
    today = [t for t in times if t.astimezone(TIMEZONE).date() == now.date()]
    cap = MAX_NEWS_PER_DAY + (1 if item.get("is_urgent") else 0)
    if len(today) >= cap:
        return False, f"بلغنا الحد اليومي للأخبار ({cap})"
    if item.get("is_urgent"):
        urgent_today = sum(
            1 for r in history + queue if r.get("is_urgent")
            and r.get("tg_published")
            and str(r.get("published_at") or r.get("tg_published_at") or "")
            .startswith(now.strftime("%Y-%m-%d")))
        if urgent_today >= 2:
            return False, "بلغنا حد الأخبار العاجلة اليوم (2)"
    if not item.get("is_urgent") and not (8 <= now.hour < 24):
        return False, "خارج ساعات نشر الأخبار (8:00–24:00)"
    if times:
        gap = (now - times[-1]).total_seconds()
        needed = URGENT_GAP_SECONDS if item.get("is_urgent") else NORMAL_GAP_SECONDS
        if not item.get("is_urgent") and now.hour >= 22:
            # Last slot of the day (22:45) sits 1h45 after the 21:00
            # slot; a strict 2h gap would silently waste it every
            # day.  100 minutes still spaces the evening posts.
            needed = min(needed, 100 * 60)
        if gap < needed:
            return False, f"الفاصل الزمني لم ينتهِ (باقي ~{int((needed-gap)//60)} دقيقة)"
        if item.get("tier") == "reserve" and not item.get("is_urgent") \
                and gap < RESERVE_AFTER_HOURS * 3600:
            return False, "خبر احتياطي: ننتظر خبرًا أهم أولًا"
    return True, ""


def _item_score(item) -> float:
    if item.get("final_score") is not None:
        return float(item["final_score"])
    return float(item.get("hype_score", 5) or 5) + 5  # legacy queue items


async def _try_instagram(bot, queue, history, item, slide_paths) -> bool:
    """Attempt IG carousel once. Telegram already succeeded, so any IG
    failure (confirmed or uncertain) finalizes the item as
    ig_failed_manual: it leaves the queue, is never retried next run,
    and the admin is alerted once to post it manually."""
    _, plain_caption = build_captions(item)
    ig_ok, ig_err, blocked = await asyncio.to_thread(
        publish_to_instagram_carousel, slide_paths, plain_caption)
    published_at = item.get("tg_published_at") or now_local().isoformat()
    if ig_ok:
        _finalize_item(queue, history, item, True, published_at)
        logger.info("Published carousel to Instagram: %s", item.get("title_ar"))
        return True
    item["ig_retries"] = item.get("ig_retries", 0) + 1
    item["last_ig_error"] = ig_err
    _finalize_item(queue, history, item, False, published_at,
                   ig_error=ig_err, ig_status="ig_failed_manual")
    await _notify_admin_ig_error(bot, item.get("title_ar", ""), ig_err)
    logger.warning("Instagram carousel failed, finalized for manual "
                   "posting (no retry next run): %s", ig_err)
    return False


# --------------------------------------------------------------------------- #
# Evergreen continuity: one designed "upcoming episodes" carousel when the
# accounts would otherwise go quiet. Hard limits: at most once a day, only
# from the morning slot onward, only if nothing was published for 12+
# hours, and never instead of a real pending news item (callers guarantee
# that). Data: AniList public GraphQL (no key), popularity-ranked,
# adult filtered.
# --------------------------------------------------------------------------- #
EVERGREEN_ENABLED = os.getenv("EVERGREEN_ENABLED", "true").lower() == "true"
EVERGREEN_MIN_QUIET_HOURS = float(os.getenv("EVERGREEN_MIN_QUIET_HOURS", "12"))


def build_evergreen_item(schedules: list, now: datetime) -> dict | None:
    """Pure builder (unit-testable): AniList airing schedules -> news item."""
    rows = []
    seen = set()
    for entry in schedules or []:
        media = entry.get("media") or {}
        if media.get("isAdult"):
            continue
        title = ((media.get("title") or {}).get("english")
                 or (media.get("title") or {}).get("romaji") or "").strip()
        airing = entry.get("airingAt")
        if not title or not airing or title.lower() in seen:
            continue
        if int(entry.get("episode") or 0) <= 0:
            continue
        seen.add(title.lower())
        rows.append((int(media.get("popularity") or 0), title,
                     int(entry.get("episode") or 0), int(airing),
                     (media.get("coverImage") or {}).get("extraLarge")))
    if len(rows) < 3:
        return None
    rows.sort(key=lambda r: -r[0])
    rows = rows[:5]
    details = []
    for _pop, title, episode, airing, _cover in rows:
        when = datetime.fromtimestamp(airing, tz=TIMEZONE)
        day = "اليوم" if when.date() == now.date() else "غدًا"
        details.append(f"{title} — الحلقة {episode} • {day} {when:%H:%M}")
    return {
        "link": f"evergreen:airing:{now:%Y-%m-%d}",
        "title_en": "Upcoming episodes (AniList)",
        "title_ar": "حلقات قادمة خلال 24 ساعة",
        "anime_name": rows[0][1],
        "news_type": "episode",
        "status": "جدول الحلقات",
        "source": "AniList",
        "post_body": ("أهم الحلقات المنتظرة في الساعات الجاية، "
                      "مرتبة حسب الشعبية:\n" + "\n".join(
                          f"• {d}" for d in details)
                      + "\n\nوش راك تستنى أكثر؟ 👀"),
        "details": details,
        "image_url": rows[0][4],
        "image_candidates": [r[4] for r in rows if r[4]],
        "is_urgent": False,
        "tier": "evergreen",
    }


def _fetch_evergreen_schedules(now: datetime) -> list:
    query = """
    query ($greater: Int, $lesser: Int) {
      Page(page: 1, perPage: 50) {
        airingSchedules(airingAt_greater: $greater,
                        airingAt_lesser: $lesser, sort: TIME) {
          airingAt episode
          media { isAdult popularity
                  title { romaji english }
                  coverImage { extraLarge } }
        }
      }
    }"""
    r = requests.post(
        "https://graphql.anilist.co",
        json={"query": query, "variables": {
            "greater": int(now.timestamp()),
            "lesser": int((now + timedelta(hours=24)).timestamp())}},
        timeout=20)
    r.raise_for_status()
    return (((r.json().get("data") or {}).get("Page") or {})
            .get("airingSchedules") or [])


async def maybe_publish_evergreen(queue, history, bot) -> bool:
    if not EVERGREEN_ENABLED:
        return False
    now = now_local()
    if not (9 <= now.hour < 22):  # daytime/evening only
        return False
    link = f"evergreen:airing:{now:%Y-%m-%d}"
    if any(h.get("link") == link for h in history):
        return False
    times = _published_times(history, queue)
    if times and (now - times[-1]).total_seconds() < EVERGREEN_MIN_QUIET_HOURS * 3600:
        return False
    try:
        item = build_evergreen_item(
            await asyncio.to_thread(_fetch_evergreen_schedules, now), now)
    except Exception as e:
        logger.warning("Evergreen fetch failed: %s", e)
        return False
    if not item:
        return False
    item["image_url"] = None
    for cover in item.get("image_candidates") or []:
        cover_img = load_image(cover, exact=True)
        if cover_img is None or image_looks_meaningless(cover_img):
            continue
        if image_already_used(image_hashes(cover), history + queue):
            continue
        safe, _quota = check_image_safety(cover, item.get("anime_name", ""))
        if safe:
            item["image_url"] = cover
            break
    if not item["image_url"]:
        item["image_fallback_designed"] = True
        _alert_admin_sync(
            "⚠️ AniScoop: منشور الحلقات القادمة سيُنشر بغلاف مصمم "
            "بلا صورة أنمي، لم تنجح أي صورة بديلة.")
    try:
        slide_paths, _mode = await asyncio.to_thread(
            export_slides, _build_news_payload_for_slides(item),
            out_dir=SLIDES_WORK_DIR / "evergreen" / now.strftime("%Y%m%d"))
        caption_html, plain = build_captions(item)
        await _send_telegram_slides(bot, TELEGRAM_CHANNEL_ID, slide_paths,
                                    caption_html)
    except Exception as e:
        if any(k in str(e).lower() for k in
               ("timed out", "timeout", "network", "connection")):
            # The album may already be live: record it as uncertain
            # so tomorrow's evergreen never repeats it, and alert.
            history.append({
                "link": link, "title_en": item["title_en"],
                "title_ar": item["title_ar"], "status": item["status"],
                "news_type": "episode", "source": "AniList",
                "tg_published": True, "tg_uncertain": True,
                "ig_published": False,
                "published_at": now.isoformat(),
            })
            save_history(history)
            _alert_admin_sync(
                "⚠️ AniScoop: إرسال منشور الحلقات القادمة غير مؤكد "
                "(timeout) — تحققي من القناة قبل أي نشر يدوي.")
            logger.warning("Evergreen send uncertain, recorded: %s",
                           _sanitize_error(e))
            return True
        logger.warning("Evergreen publish failed: %s", _sanitize_error(e))
        return False
    ig_ok, ig_err = False, "missing credentials"
    if IG_USER_ID and IG_ACCESS_TOKEN:
        ig_ok, ig_err, _blocked = await asyncio.to_thread(
            publish_to_instagram_carousel, slide_paths, plain)
    history.append({
        "link": link, "title_en": item["title_en"],
        "title_ar": item["title_ar"], "status": item["status"],
        "news_type": "episode", "source": "AniList",
        "image_fallback_designed": bool(item.get("image_fallback_designed")),
        "media_mode": "carousel",
        "image_url": item.get("image_url"),
        "image_hashes": image_hashes(item["image_url"])
        if item.get("image_url") else [],
        "tg_published": True,
        "ig_published": bool(ig_ok),
        "ig_status": "published" if ig_ok else "ig_failed_manual",
        "ig_error": "" if ig_ok else ig_err,
        "published_at": now.isoformat(),
    })
    save_history(history)
    if not ig_ok:
        await _notify_admin_ig_error(bot, item["title_ar"], ig_err)
    logger.info("Published evergreen episodes carousel (IG ok=%s)", ig_ok)
    return True


async def process_queue():
    queue, history = load_queue(), load_history()
    if not queue:
        bot = Bot(token=TELEGRAM_BOT_TOKEN, request=HTTPXRequest(connect_timeout=30, read_timeout=180, write_timeout=180, pool_timeout=30))
        await maybe_publish_evergreen(queue, history, bot)
        return
    now = now_local()
    bot = Bot(token=TELEGRAM_BOT_TOKEN, request=HTTPXRequest(connect_timeout=30, read_timeout=180, write_timeout=180, pool_timeout=30))

    # Expire stale items so old news never publishes late.
    fresh = []
    for item in queue:
        if item.get("tg_published"):
            fresh.append(item)
            continue
        try:
            queued = datetime.fromisoformat(item.get("queued_at", ""))
            if not queued.tzinfo:
                queued = queued.replace(tzinfo=TIMEZONE)
        except ValueError:
            queued = now
        ttl = 24 if item.get("is_urgent") else (36 if item.get("tier") == "reserve" else 48)
        published_raw = item.get("published_at")
        try:
            published_dt = datetime.fromisoformat(published_raw) \
                if published_raw else None
            if published_dt and not published_dt.tzinfo:
                published_dt = published_dt.replace(tzinfo=TIMEZONE)
        except ValueError:
            published_dt = None
        too_old = published_dt and now - published_dt > timedelta(hours=96)
        if too_old or now - queued > timedelta(hours=ttl):
            history.append({"link": item.get("link"),
                            "title_en": item.get("title_en"),
                            "status": "منتهي الصلاحية"})
        else:
            fresh.append(item)
    if len(fresh) != len(queue):
        queue[:] = fresh
        save_queue(queue)
        save_history(history)

    # 1) Legacy items already on Telegram whose Instagram post failed in
    # an earlier run: never retry them. Finalize as ig_failed_manual and
    # alert the admin once to post manually from the channel.
    for item in [i for i in queue if i.get("tg_published")]:
        reason = item.get("last_ig_error") or "فشل نشر إنستغرام في دورة سابقة"
        _finalize_item(queue, history, item, False,
                       item.get("tg_published_at") or now_local().isoformat(),
                       ig_error=reason, ig_status="ig_failed_manual")
        await _notify_admin_ig_error(bot, item.get("title_ar", ""), reason)
        logger.warning("Legacy Telegram-only item finalized for manual "
                       "Instagram posting (no retry): %s",
                       item.get("title_ar"))

    # 2) Best pending item first — urgent, then final score, then oldest.
    pending = [i for i in queue if not i.get("tg_published")
               and i.get("queue_state", "pending") == "pending"]
    if not pending:
        await maybe_publish_evergreen(queue, history, bot)
        return
    pending.sort(key=lambda i: (0 if i.get("is_urgent") else 1,
                                0 if i.get("tier", "regular") == "regular" else 1,
                                -_item_score(i), i.get("queued_at", "")))
    # Try candidates in order: one blocked/duplicate/rejected
    # item must not silence the whole run.
    for item in pending:
        ok, why = _can_publish(item, history, queue)
        if not ok:
            if "احتياطي" in why or "العاجلة" in why:
                continue
            logger.info("No news publish this run: %s", why)
            return

        if item.get("image_url") and not item.get("image_hashes"):
            item["image_hashes"] = image_hashes(item["image_url"])
            save_queue(queue)
        if is_duplicate_story(item.get("title_en", ""), history,
                              item.get("post_body", ""),
                              item.get("anime_name", ""),
                              item.get("news_type", ""),
                              subjects=item.get("image_subjects")):
            queue.remove(item)
            history.append({"link": item.get("link"),
                            "title_en": item.get("title_en"),
                            "status": "تخطي - خبر مكرر",
                            "recorded_at": now_local().isoformat()})
            save_queue(queue)
            save_history(history)
            logger.info("Blocked duplicate story at publish: %s",
                        item.get("title_en"))
            continue
        if image_already_used(item.get("image_hashes") or [], history):
            event = (item.get("story_fingerprint") or {}).get("event") or \
                story_fingerprint(item.get("title_en", ""),
                                  item.get("post_body", ""),
                                  item.get("anime_name", ""),
                                  item.get("news_type", ""))["event"]
            if event == "poster":
                # Same poster already published recently: never twice.
                queue.remove(item)
                history.append({"link": item.get("link"),
                                "title_en": item.get("title_en"),
                                "status": "تكرار - نفس الصورة",
                                "recorded_at": now_local().isoformat()})
                save_queue(queue)
                save_history(history)
                logger.info("Blocked duplicate poster at publish: %s",
                            item.get("title_en"))
                continue
            used = _used_image_hashes(history + queue, exclude=item)
            alt_url, alt_w = get_best_safe_image(
                {"_images": item.get("entry_images") or []},
                item.get("title_en", ""), item.get("anime_name", ""),
                item.get("source", ""), item.get("news_type", ""),
                item.get("image_subjects"),
                item.get("image_event_query", ""),
                exclude_hashes=used + (item.get("image_hashes") or []))
            item["image_url"] = alt_url
            item["image_width"] = alt_w
            item["image_hashes"] = image_hashes(alt_url) if alt_url else []
            item["image_verified"] = bool(alt_url)
            save_queue(queue)
            logger.info("Duplicate image replaced at publish: %s",
                        item.get("title_en"))

        if not item.get("image_url"):
            used = _used_image_hashes(history + queue, exclude=item)
            alt_url, alt_w = get_best_safe_image(
                {"_images": item.get("entry_images") or []},
                item.get("title_en", ""), item.get("anime_name", ""),
                item.get("source", ""), item.get("news_type", ""),
                item.get("image_subjects"),
                item.get("image_event_query", ""),
                exclude_hashes=used)
            if alt_url:
                item["image_url"], item["image_width"] = alt_url, alt_w
                item["image_hashes"] = image_hashes(alt_url)
                item["image_verified"] = True
                save_queue(queue)
        if item.get("image_url") and not item.get("image_verified"):
            current_img = load_image(item["image_url"], exact=True)
            if current_img is not None and \
                    image_looks_meaningless(current_img):
                safe, quota_err = False, False
            else:
                safe, quota_err = check_image_safety(
                    item["image_url"], item.get("anime_name", ""))
            if safe:
                item["image_verified"] = True
                save_queue(queue)
            elif quota_err:
                return
            else:
                # Rejected/meaningless picture: search a relevant
                # alternate excluding every used image before any
                # designed-cover fallback.
                used = _used_image_hashes(history + queue, exclude=item)
                alt_url, alt_w = get_best_safe_image(
                    {"_images": item.get("entry_images") or []},
                    item.get("title_en", ""), item.get("anime_name", ""),
                    item.get("source", ""), item.get("news_type", ""),
                    item.get("image_subjects"),
                    item.get("image_event_query", ""),
                    exclude_hashes=used + (item.get("image_hashes") or []))
                if alt_url:
                    item["image_url"], item["image_width"] = alt_url, alt_w
                    item["image_hashes"] = image_hashes(alt_url)
                    item["image_verified"] = True
                    save_queue(queue)
                elif is_high_priority_news(item):
                    item["image_url"] = None
                    item["image_hashes"] = []
                    save_queue(queue)
                else:
                    item["queue_state"] = "rejected_image"
                    save_queue(queue)
                    continue
        if not item.get("image_url"):
            # Designed cover is the last resort, never silent.
            item["image_fallback_designed"] = True
            if not item.get("image_fallback_alerted"):
                item["image_fallback_alerted"] = True
                save_queue(queue)
                _alert_admin_sync(
                    "⚠️ AniScoop: خبر «"
                    + str(item.get("title_ar") or item.get("title_en", ""))
                    + "» سيُنشر بغلاف مصمم بلا صورة أنمي، لم تنجح أي "
                      "صورة بديلة بعد إعادة البحث.")

        try:
            slide_paths, _mode = await asyncio.to_thread(
                export_slides, _build_news_payload_for_slides(item),
                out_dir=_slide_dir(item))
        except Exception as e:
            item["retries"] = item.get("retries", 0) + 1
            if item["retries"] >= MAX_RETRIES:
                item["queue_state"] = "failed_slides"
            save_queue(queue)
            logger.warning("Slide export failed: %s", e)
            continue

        caption_html, _ = build_captions(item)
        try:
            await _send_telegram_slides(bot, TELEGRAM_CHANNEL_ID, slide_paths,
                                        caption_html)
        except Exception as e:
            err = _sanitize_error(e)
            if any(k in err.lower() for k in
                   ("timed out", "timeout", "network", "connection")):
                # Album may already be on the channel: never resend.
                item["tg_published"] = True
                item["tg_published_at"] = now_local().isoformat()
                save_queue(queue)
                _alert_admin_sync(
                    "⚠️ AniScoop: إرسال Telegram غير مؤكد لخبر «"
                    + str(item.get("title_ar", "")) + "» — تحققي من "
                    "القناة، لن يُعاد الإرسال تلقائيًا. السبب: "
                    + err[:200])
                logger.warning("Telegram send uncertain, held: %s", err)
                return
            item["retries"] = item.get("retries", 0) + 1
            if item["retries"] >= MAX_RETRIES:
                item["queue_state"] = "failed"
            save_queue(queue)
            logger.warning("Telegram publish failed: %s", err)
            return

        item["tg_published"] = True
        item["tg_published_at"] = now_local().isoformat()
        item["exported_slides"] = [str(p) for p in slide_paths]
        save_queue(queue)
        logger.info("Published to Telegram: %s", item.get("title_ar"))

        if not (IG_USER_ID and IG_ACCESS_TOKEN):
            _finalize_item(queue, history, item, False, item["tg_published_at"],
                           ig_error="missing credentials",
                           ig_status="ig_failed_manual")
            await _notify_admin_ig_error(bot, item.get("title_ar", ""),
                                         "missing credentials")
            return
        await _try_instagram(bot, queue, history, item, slide_paths)
        return  # one news post per run, as before


def dry_run_news() -> None:
    """Full news dry-run: collect, AI-analyse, render and host slides.

    Sends nothing to Telegram/Instagram and writes no queue/history state,
    so a test run can never mark real news as published.
    """
    history, queue = load_history(), load_queue()
    known_links = {i.get("link") for i in history + queue}
    candidates = gather_candidates(known_links)
    logger.info("[dry] Candidates gathered: %d", len(candidates))
    for c in candidates[:15]:
        logger.info("[dry] pre=%.1f src=%s trending=%s | %s",
                    c["pre_score"], c["source"], c["trending"], c["title_en"])
    if not candidates:
        logger.info("[dry] No candidates right now; nothing to render.")
        return
    cand = candidates[0]
    title, link = cand["title_en"], cand["link"]
    full_text = fetch_full_article_text(link)
    content = full_text if len(full_text) > len(cand["summary"]) else cand["summary"]
    ai = {}
    try:
        ai = analyze_and_write_post(title, content, history,
                                    cand["source"], cand["trending"])
        logger.info("[dry] AI analysis: should_publish=%s hype=%s "
                    "popularity=%s title_ar=%s",
                    ai.get("should_publish"), ai.get("hype_score"),
                    ai.get("popularity_score"), ai.get("title_ar"))
    except Exception as e:
        logger.warning("[dry] AI analysis failed, rendering with the "
                       "original title instead: %s", e)
    image_url = None
    try:
        image_url, _w = get_best_safe_image(
            cand["entry"], title, ai.get("anime_name", ""), cand["source"],
            ai.get("news_type", ""), ai.get("image_subjects"),
            ai.get("image_event_query", ""))
    except Exception as e:
        logger.warning("[dry] Image selection failed: %s", e)
    item = {
        "link": link, "title_en": title,
        "title_ar": _clean_title_no_brackets(ai.get("title_ar", title)),
        "status": ai.get("status", "رسمي"),
        "news_type": ai.get("news_type", "announcement"),
        "anime_name": ai.get("anime_name", ""),
        "post_body": ai.get("post_text", ""),
        "details": ai.get("details") or [],
        "source": cand["source"], "image_url": image_url,
        "is_urgent": bool(ai.get("is_urgent", False)),
    }
    slide_paths, mode = export_slides(
        _build_news_payload_for_slides(item),
        out_dir=SLIDES_WORK_DIR / "dry_run")
    logger.info("[dry] Rendered %d slides (mode=%s): %s",
                len(slide_paths), mode,
                ", ".join(p.name for p in slide_paths))
    urls = host_slides(slide_paths)
    if urls and len(urls) >= 2:
        logger.info("[dry] Slide hosting OK outside GitHub: %d public "
                    "JPEG URLs ready for Instagram.", len(urls))
    else:
        logger.warning("[dry] Slide hosting FAILED; Instagram would "
                       "keep this item queued for retry.")
    logger.info("[dry] News dry-run complete. Nothing was published "
                "and no state was saved.")



def main():
    parser = argparse.ArgumentParser(description="AniScoop news publisher")
    parser.add_argument("--collect-only", action="store_true")
    parser.add_argument("--publish-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true",
                        help="Collect, analyse, render and host slides; "
                             "publish nothing, save no state")
    args = parser.parse_args()

    if args.dry_run or os.getenv("NEWS_DRY_RUN", "false").lower() == "true":
        dry_run_news()
        return
    run_once = os.getenv("RUN_ONCE", "false").lower() == "true"
    while True:
        failed = False
        if not args.publish_only:
            try:
                collect_news_to_queue()
            except Exception as e:
                failed = True
                logger.error("Collect error: %s", _sanitize_error(e),
                             exc_info=True)
                _alert_admin_sync(
                    f"⚠️ AniScoop: فشل جمع الأخبار: {_sanitize_error(e)[:300]}")
        if not args.collect_only:
            try:
                asyncio.run(process_queue())
            except Exception as e:
                failed = True
                logger.error("Publish error: %s", _sanitize_error(e),
                             exc_info=True)
                _alert_admin_sync(
                    f"⚠️ AniScoop: فشل نشر الأخبار: {_sanitize_error(e)[:300]}")
        if run_once or args.collect_only or args.publish_only:
            # Honest exit code: a failed run must not look successful
            # to the guard, or the backup slot gets suppressed.
            raise SystemExit(1 if failed else 0)
        time.sleep(CHECK_INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
