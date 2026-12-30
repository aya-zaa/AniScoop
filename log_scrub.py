"""Secret scrubbing for logs, alerts and saved errors.

httpx (under python-telegram-bot) logs every request URL at INFO,
and the Telegram Bot API puts the bot token inside that URL.  A
filter on the root *handlers* (not a logger) therefore scrubs every
record, including library records and tracebacks, before it can
reach a log file or artifact.
"""
import logging
import os
import re
import traceback

_SECRET_ENV = (
    "TELEGRAM_BOT_TOKEN", "IG_ACCESS_TOKEN", "GROQ_API_KEY",
    "OPENROUTER_API_KEY", "GEMINI_API_KEY", "CLOUDINARY_API_KEY",
    "CLOUDINARY_API_SECRET", "YT_COOKIES",
)
_PATTERNS = (
    re.compile(r"bot\d{6,}:[A-Za-z0-9_-]{20,}"),
    re.compile(r"(access_token=)[^&\s\"']+"),
    re.compile(r"(Authorization:\s*(?:Bearer|OAuth)\s+)\S+", re.I),
)


def scrub_text(text) -> str:
    out = str(text)
    for name in _SECRET_ENV:
        value = os.getenv(name)
        if value and len(value) >= 8:
            out = out.replace(value, "***")
    out = _PATTERNS[0].sub("bot***", out)
    out = _PATTERNS[1].sub(r"\1***", out)
    out = _PATTERNS[2].sub(r"\1***", out)
    return out


class _ScrubFilter(logging.Filter):
    def filter(self, record):
        try:
            record.msg = scrub_text(record.getMessage())
            record.args = ()
        except Exception:
            pass
        if record.exc_info and record.exc_info[0] is not None:
            # Format now and scrub: the handler would otherwise
            # render the raw exception (with any token) itself.
            record.exc_text = scrub_text("".join(
                traceback.format_exception(*record.exc_info)))
            record.exc_info = None
        elif record.exc_text:
            record.exc_text = scrub_text(record.exc_text)
        return True


def install_log_scrub():
    """Silence URL-logging libraries and scrub every log record."""
    for name in ("httpx", "httpcore", "telegram", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)
    flt = _ScrubFilter()
    root = logging.getLogger()
    for handler in root.handlers:
        handler.addFilter(flt)
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.addFilter(flt)
        root.addHandler(handler)
