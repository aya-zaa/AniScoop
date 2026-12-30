"""Shared Arabic/Latin text wrapping for slides and Reels.

One implementation for every rendered surface: a fix here covers
carousel titles, detail slides, and the Reel overlay alike.  The
previous per-file copies drifted, and the Reel copy glued a whole
Latin title into one unit wider than the 1080px frame.
"""
from __future__ import annotations

import re

_LATIN_WORD = re.compile(r"[A-Za-z0-9:'.-]+")


def _text_width(draw, text, font) -> float:
    return draw.textlength(text, font=font, direction="rtl", language="ar")


def wrap_text(draw, text, font, max_width, max_lines) -> list[str]:
    """Wrap ``text`` to lines no wider than ``max_width``.

    Short Latin names ("Jujutsu Kaisen") stay together only while the
    joined unit still fits; gluing a whole Latin title into one
    "word" pushed it outside the slide/Reel.  Any single unit still
    wider than the frame is split by characters.
    """
    raw_words = (text or "").split()
    words: list[str] = []
    for word in raw_words:
        if words and _LATIN_WORD.fullmatch(word) \
                and _LATIN_WORD.fullmatch(words[-1].split()[-1]) \
                and _text_width(draw, f"{words[-1]} {word}", font) <= max_width:
            words[-1] = f"{words[-1]} {word}"
        else:
            words.append(word)
    split_words: list[str] = []
    for word in words:
        while _text_width(draw, word, font) > max_width and len(word) > 1:
            cut = max(1, int(len(word) * max_width /
                             max(1.0, _text_width(draw, word, font))))
            while cut > 1 and _text_width(draw, word[:cut], font) > max_width:
                cut -= 1
            split_words.append(word[:cut])
            word = word[cut:]
        split_words.append(word)
    lines: list[str] = []
    current = ""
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
    elif lines and len(lines) >= max_lines and current:
        lines[-1] = lines[-1].rstrip(" .،") + "…"
    return lines
