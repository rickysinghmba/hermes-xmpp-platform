"""Pure helpers for the XMPP adapter: no Hermes or slixmpp imports, so they are easy to test."""

from __future__ import annotations

import re
from typing import Iterable, Optional

_TRUTHY = {"1", "true", "yes", "on"}
_FALSY = {"0", "false", "no", "off"}

# Characters that are never valid in the local or domain part of a JID we accept as a target.
_JID_FORBIDDEN = set(" \t\r\n\x00\"&'<>")


def as_bool(value, default: bool) -> bool:
    """Read a config/env flag. Unknown text keeps the default."""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in _TRUTHY:
        return True
    if text in _FALSY:
        return False
    return default


def split_csv(value) -> list[str]:
    """Split a comma-separated string (or pass a list through) into trimmed, non-empty items."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        items: Iterable = value
    else:
        items = str(value).split(",")
    return [str(item).strip() for item in items if str(item).strip()]


def bare_jid(jid: str) -> str:
    """``user@host/resource`` -> ``user@host``, lower-cased. Empty string when there is nothing."""
    text = str(jid or "").strip()
    return text.split("/", 1)[0].lower()


def resource_of(jid: str) -> str:
    """The resource part of a full JID (a room nickname for occupant JIDs). Case is kept."""
    text = str(jid or "").strip()
    return text.split("/", 1)[1] if "/" in text else ""


def is_valid_bare_jid(jid: str) -> bool:
    """A conservative check for a ``local@domain`` address used as a send target."""
    text = str(jid or "")
    if not text or len(text) > 2047 or "/" in text or any(ch in _JID_FORBIDDEN for ch in text):
        return False
    local, sep, domain = text.partition("@")
    return bool(sep and local and domain and "@" not in domain)


def strip_mention(text: str, nick: str) -> Optional[str]:
    """If ``text`` addresses ``nick``, return it without the address; else ``None``.

    Accepts ``nick: hi``, ``nick, hi``, ``@nick hi`` at the start, and ``@nick`` anywhere.
    A nick that only appears inside another word is not a mention.
    """
    if not nick:
        return None
    body = (text or "").strip()
    escaped = re.escape(nick)
    lead = re.match(rf"^@?{escaped}(?:[:,]\s*|\s+|$)", body, flags=re.IGNORECASE)
    if lead:
        return body[lead.end():].strip()
    inline = re.search(rf"(?<![\w@])@{escaped}(?![\w-])", body, flags=re.IGNORECASE)
    if inline:
        return (body[:inline.start()] + body[inline.end():]).strip()
    return None


_STYLING_RULES = (
    (re.compile(r"!\[([^\]]*)\]\(([^)]+)\)"), r"\2"),          # images -> url
    (re.compile(r"\[([^\]]+)\]\(([^)]+)\)"), r"\1 (\2)"),      # links -> text (url)
    (re.compile(r"\*\*(.+?)\*\*", re.S), r"*\1*"),             # bold -> XEP-0393 strong
    (re.compile(r"__(.+?)__", re.S), r"*\1*"),
    (re.compile(r"^#{1,6}\s+(.+)$", re.M), r"*\1*"),           # headings -> strong line
)


def to_message_styling(text: str) -> str:
    """Convert common Markdown to XEP-0393 Message Styling, which XMPP clients render.

    Code spans and fenced blocks are already valid styling and are left untouched.
    """
    parts = re.split(r"(```.*?```|`[^`\n]+`)", text or "", flags=re.S)
    for index in range(0, len(parts), 2):  # even indexes are outside code
        chunk = parts[index]
        for pattern, replacement in _STYLING_RULES:
            chunk = pattern.sub(replacement, chunk)
        parts[index] = chunk
    return "".join(parts)


def chunk_text(text: str, limit: int) -> list[str]:
    """Split ``text`` into pieces of at most ``limit`` characters, preferring paragraph, line, then space."""
    text = (text or "").strip()
    if limit <= 0 or len(text) <= limit:
        return [text] if text else []
    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = -1
        for separator in ("\n\n", "\n", " "):
            cut = rest.rfind(separator, 0, limit + 1)
            if cut > limit // 3:
                break
            cut = -1
        if cut == -1:
            cut = limit
        chunks.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    if rest:
        chunks.append(rest)
    return chunks


def clean_text(text: str) -> str:
    """Drop characters that are not allowed in XML 1.0 character data."""
    return "".join(ch for ch in (text or "") if ch in "\t\n\r" or (ord(ch) >= 0x20 and ord(ch) not in (0xFFFE, 0xFFFF)))
