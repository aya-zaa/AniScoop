#!/usr/bin/env python3
"""
AniScoop Video AI — مزوّد الذكاء الاصطناعي الخاص بخط الفيديو فقط.

الفصل مقصود: المنشورات (main.py) تبقى على Groq/OpenRouter بحصتها،
والفيديوات (trailers.py) تستعمل Gemini أساسًا بحصة مستقلة تمامًا،
حتى لا تسرق ترجمةُ التريلرات وفحصُ لقطاته حصةَ الأخبار ولا العكس.

- الأساس: Gemini عبر واجهته المتوافقة مع OpenAI (نفس مكتبة openai
  المستعملة أصلًا في المشروع، فلا تبعية جديدة).
- إن لم يوجد GEMINI_API_KEY في البيئة، لا يتعطل شيء: يرجع خط الفيديو
  تلقائيًا إلى Groq ثم OpenRouter كما كان قبل هذا الفصل.
- اسم النموذج قابل للضبط من البيئة لأن النماذج المجانية وحدودها
  تتغير؛ الافتراضي Flash-Lite لأنه الأوسع حصة في الفئة المجانية
  ومتعدد الوسائط (نص + صور) فيصلح للترجمة والـhook وفحص اللقطات.
"""
import base64
import logging
import os

logger = logging.getLogger("AniScoop.VideoAI")

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
VIDEO_AI_MODEL = os.getenv("VIDEO_AI_MODEL", "gemini-3.5-flash-lite").strip()
VIDEO_AI_FALLBACK_MODEL = os.getenv(
    "VIDEO_AI_FALLBACK_MODEL", "gemini-3.1-flash-lite").strip()
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"

_client = None


def is_configured() -> bool:
    """True when a Gemini key is present (value is never logged)."""
    return bool(GEMINI_API_KEY)


def models() -> list[str]:
    out = []
    for m in (VIDEO_AI_MODEL, VIDEO_AI_FALLBACK_MODEL):
        if m and m not in out:
            out.append(m)
    return out


def provider_order() -> list[str]:
    """Video pipeline provider order, for logs/tests (names only)."""
    order = ["Gemini"] if is_configured() else []
    return order + ["Groq", "OpenRouter"]


def _gemini_client():
    global _client
    if _client is None:
        from openai import OpenAI
        _client = OpenAI(base_url=GEMINI_BASE_URL, api_key=GEMINI_API_KEY,
                         timeout=60, max_retries=0)
    return _client


def llm_video(prompt: str, max_tokens: int = 2000) -> str:
    """One text completion from Gemini. Raises on failure so the caller
    can fall back to the legacy providers. Flash models may spend tokens
    thinking, so never send a tiny max_tokens."""
    if not is_configured():
        raise RuntimeError("GEMINI_API_KEY not configured")
    last = None
    for model in models():
        try:
            r = _gemini_client().chat.completions.create(
                model=model,
                messages=[{"role": "user", "content": prompt}],
                max_tokens=max(max_tokens, 1024),
            )
            content = (r.choices[0].message.content or "").strip()
            if content:
                return content
            raise ValueError("empty response")
        except Exception as e:  # quota, model retired, network...
            last = e
            logger.warning("Gemini video model %s failed: %s", model, e)
    raise RuntimeError(f"Gemini video models failed: {last}")


def vision_is_safe(data: bytes, content_type: str = "image/jpeg"):
    """Family-safety verdict for one frame: True/False, or None when
    Gemini is unavailable (caller then tries the legacy provider)."""
    if not is_configured():
        return None
    b64 = base64.b64encode(data).decode("utf-8")
    prompt = (
        "Inspect this anime image (a video frame or thumbnail) strictly for a "
        "family-friendly audience. Reply with ONLY a JSON object: {\"safe\": true} "
        "or {\"safe\": false}. Set safe to false if it contains any nudity, revealing "
        "outfits, suggestive poses, ecchi, fanservice, sexually suggestive themes, "
        "gore, or explicit content."
    )
    for model in models():
        try:
            r = _gemini_client().chat.completions.create(
                model=model,
                messages=[{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url",
                         "image_url": {"url": f"data:{content_type};base64,{b64}"}},
                    ],
                }],
                max_tokens=1024,
            )
            raw = (r.choices[0].message.content or "").strip()
            start, end = raw.find("{"), raw.rfind("}") + 1
            if start < 0 or end <= start:
                raise ValueError("no JSON in vision response")
            import json
            result = json.loads(raw[start:end])
            return result.get("safe") is True  # "false" string is truthy
        except Exception as e:
            logger.warning("Gemini vision model %s failed: %s", model, e)
    return None
