"""Format track titles for listeners while preserving source metadata."""

import re

_LABEL = r"explicit|clean(?: version)?|clear(?: version)?|без мата|без ненормативной лексики|с (?:использованием|содержанием) ненормативной лексики|ненормативная лексика"
_SUFFIX = re.compile(rf"\s*(?:\(\s*(?:{_LABEL})\s*\)|\[\s*(?:{_LABEL})\s*\])$", re.IGNORECASE)
_TRAILING_TAGS = re.compile(r"(?:\s*(?:\([^()]+\)|\[[^\[\]]+\]))+$")
_TAG = re.compile(r"\s*(?:\([^()]+\)|\[[^\[\]]+\])")


def display_title(title: str) -> str:
    tail = _TRAILING_TAGS.search(title.rstrip())
    if tail is None:
        return title
    clean = title[:tail.start()] + _TAG.sub(
        lambda tag: "" if _SUFFIX.fullmatch(tag[0]) else tag[0], tail[0],
    )
    return clean.strip() or title


def title_content_markers(title: str) -> list[str]:
    tail = _TRAILING_TAGS.search(title.rstrip())
    if tail is None:
        return []
    return [tag[0].strip()[1:-1].strip().casefold()
            for tag in _TAG.finditer(tail[0]) if _SUFFIX.fullmatch(tag[0])]
