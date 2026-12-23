# -*- coding: utf-8 -*-
"""Stage D.11.5 — HTML-aware, UTF-16-safe Telegram /start long message splitter & sender."""

from __future__ import annotations

import logging
import re
from typing import Any, Callable

DEFAULT_MAX_CHARS = 3900
# Tokenize HTML tags, HTML entities, and plain-text runs atomically so tags/entities are NEVER split.
_TOKEN_RE = re.compile(
    r"(<(?:/[a-zA-Z][\w-]*|[a-zA-Z][\w-]*(?:\s+[^>]*)?)>|&(?:#\d+|#x[0-9a-fA-F]+|[a-zA-Z]+);)"
)
_OPEN_TAG_RE = re.compile(r"^<([a-zA-Z][\w-]*)(?:\s+[^>]*)?>$")
_CLOSE_TAG_RE = re.compile(r"^</([a-zA-Z][\w-]*)>$")
_SELF_CLOSING_TAGS = frozenset({"br", "hr", "img"})


def utf16_len(text: str) -> int:
    """Returns length in UTF-16 code units (matching Telegram Bot API message length semantics)."""
    return len(text.encode("utf-16-le")) // 2


def _closing_tags(stack: list[tuple[str, str]]) -> str:
    return "".join(f"</{name}>" for name, _ in reversed(stack))


def _reopening_tags(stack: list[tuple[str, str]]) -> str:
    return "".join(open_tag for _, open_tag in stack)


def _split_plain_text(text: str, avail_utf16: int, preserve_ws: bool) -> tuple[str, str]:
    """Splits plain text to fit within `avail_utf16` UTF-16 code units without breaking words when possible."""
    if utf16_len(text) <= avail_utf16:
        return text, ""
    if avail_utf16 <= 0:
        return "", text
    # Find max character prefix fitting within avail_utf16
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if utf16_len(text[:mid]) <= avail_utf16:
            lo = mid
        else:
            hi = mid - 1
    max_idx = lo
    if max_idx <= 0:
        return "", text
    window = text[:max_idx]
    cut = -1
    if not preserve_ws:
        for sep in ("\n", " · ", " | ", ", ", " "):
            pos = window.rfind(sep)
            if pos > max_idx // 4:
                cut = pos + len(sep)
                break
    else:
        pos = window.rfind("\n")
        if pos > 0:
            cut = pos + 1
    if cut <= 0:
        cut = max_idx
    return text[:cut], text[cut:]


def split_telegram_html(text: str, limit: int = DEFAULT_MAX_CHARS) -> list[str]:
    """
    Splits a Telegram HTML message into ordered chunks whose UTF-16 length is <= `limit` (default 3900).
    - Never splits inside an HTML tag or HTML entity.
    - Closes open formatting tags at the end of a chunk and reopens them at the start of the next.
    - Preserves whitespace/indentation inside `<pre>` blocks.
    """
    if limit is None:
        max_len = DEFAULT_MAX_CHARS
    else:
        max_len = int(limit)
        if max_len < 50:
            raise ValueError(f"limit must be >= 50, got {limit}")

    src = str(text or "")
    if not src.strip():
        return []
    if utf16_len(src) <= max_len:
        return [src]

    chunks: list[str] = []
    stack: list[tuple[str, str]] = []
    buf = ""

    def _flush() -> None:
        nonlocal buf
        if buf:
            closed = buf + _closing_tags(stack)
            if closed.strip():
                chunks.append(closed)
        buf = _reopening_tags(stack)

    tokens = [t for t in _TOKEN_RE.split(src) if t]
    for tok in tokens:
        m_open = _OPEN_TAG_RE.match(tok)
        m_close = _CLOSE_TAG_RE.match(tok)

        if m_open:
            tag_name = m_open.group(1).lower()
            if tag_name in _SELF_CLOSING_TAGS:
                if utf16_len(buf) + utf16_len(tok) + utf16_len(_closing_tags(stack)) > max_len and buf:
                    _flush()
                buf += tok
                continue
            close_overhead = utf16_len(_closing_tags(stack)) + len(tag_name) + 3
            if utf16_len(buf) + utf16_len(tok) + close_overhead > max_len and buf and buf != _reopening_tags(stack):
                _flush()
            buf += tok
            stack.append((tag_name, tok))
            continue

        if m_close:
            tag_name = m_close.group(1).lower()
            buf += tok
            for i in range(len(stack) - 1, -1, -1):
                if stack[i][0] == tag_name:
                    stack.pop(i)
                    break
            continue

        # HTML entity token (atomic)
        if tok.startswith("&") and tok.endswith(";") and len(tok) <= 12:
            if utf16_len(buf) + utf16_len(tok) + utf16_len(_closing_tags(stack)) > max_len and buf:
                _flush()
            buf += tok
            continue

        # Plain text run
        in_pre = any(name == "pre" for name, _ in stack)
        remaining = tok
        while remaining:
            avail = max_len - utf16_len(buf) - utf16_len(_closing_tags(stack))
            if utf16_len(remaining) <= avail:
                buf += remaining
                remaining = ""
                break
            head, tail = _split_plain_text(remaining, avail, preserve_ws=in_pre)
            if head:
                buf += head
                remaining = tail
            if remaining:
                if buf and buf != _reopening_tags(stack):
                    _flush()
                else:
                    # Single unit exceeds max_len even on an empty chunk: take max fitting prefix
                    h2, t2 = _split_plain_text(remaining, max(1, max_len - utf16_len(buf) - utf16_len(_closing_tags(stack))), preserve_ws=in_pre)
                    if not h2:
                        h2, t2 = remaining[0], remaining[1:]
                    buf += h2
                    remaining = t2
                    if remaining:
                        _flush()

    if buf and buf != _reopening_tags(stack):
        final = buf + _closing_tags(stack)
        if final.strip():
            chunks.append(final)
    return chunks


def send_chunked_html(
    chat_id: Any,
    text: str,
    send_fn: Callable[..., Any],
    *,
    limit: int = DEFAULT_MAX_CHARS,
    parse_mode: str = "HTML",
    logger_obj: logging.Logger | None = None,
) -> dict[str, Any]:
    """
    Sends `text` as ordered Telegram messages (<= `limit` UTF-16 code units each).
    - Preserves `parse_mode`.
    - Stops on first failure (never retries already-sent or failed chunks to avoid duplicates).
    - Logs the exact failed chunk index (1-based) and returns structured partial-delivery status.
    """
    log = logger_obj or logging.getLogger(__name__)
    chunks = split_telegram_html(text, limit=limit)
    if not chunks:
        return {"ok": True, "total": 0, "sent": 0, "failed_index": None, "error": ""}

    sent = 0
    for idx, chunk in enumerate(chunks, start=1):
        try:
            send_fn(chat_id, chunk, parse_mode=parse_mode)
            sent += 1
        except Exception as exc:
            err = f"{type(exc).__name__}: {exc}"
            log.error(
                "Telegram chunked send failed at chunk %d/%d (sent=%d, chat=%s): %s",
                idx, len(chunks), sent, "***", err,
            )
            return {
                "ok": False,
                "total": len(chunks),
                "sent": sent,
                "failed_index": idx,
                "error": err,
            }
    return {"ok": True, "total": len(chunks), "sent": sent, "failed_index": None, "error": ""}
