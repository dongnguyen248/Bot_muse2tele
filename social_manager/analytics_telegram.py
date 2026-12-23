# -*- coding: utf-8 -*-
"""
Opt-in Telegram management commands for Analytics & Daily Channel Management Report.
Reuses the existing Muse2Tele TeleBot and `is_admin_fn` (no second bot).
NOT auto-registered on import — must be explicitly wired after owner approval.

Command overlap note (M4):
`social_manager/telegram_ui.py` currently registers `/daily_report` and `/analytics`.
When wiring this module into `muse_telebot.py`, replace or alias the legacy handlers in
`telegram_ui.py` so only one handler owns each command.
"""

from __future__ import annotations

import html
import re
from typing import Any, Callable

from .analytics import AnalyticsService
from .content_strategy import ContentStrategyScheduler

TELEGRAM_SAFE_LIMIT = 3800
_TAG_RE = re.compile(r"<(/?)([a-zA-Z0-9]+)(?:\s[^>]*)?>|&[a-zA-Z0-9#]+;")


def _open_tag_stack(fragment: str) -> list[tuple[str, str]]:
    stack: list[tuple[str, str]] = []
    for m in _TAG_RE.finditer(fragment):
        raw = m.group(0)
        if raw.startswith("&") or raw.endswith("/>"):
            continue
        is_close = bool(m.group(1))
        name = m.group(2).lower()
        if is_close:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx][0] == name:
                    stack.pop(idx)
                    break
        else:
            stack.append((name, raw))
    return stack


def split_html_message(text: str, limit: int = TELEGRAM_SAFE_LIMIT) -> list[str]:
    """
    Splits HTML text into valid Telegram chunks <= `limit` characters without ever
    splitting inside an HTML tag (`<...>`) or entity (`&...;`).
    Automatically closes open simple tags at the end of a chunk and reopens them in the next.
    """
    if not text:
        return []
    if len(text) <= limit:
        return [text]

    # Tokenize into atomic units: HTML tags, HTML entities, or individual characters
    tokens: list[tuple[str, str]] = []  # (kind, raw)
    pos = 0
    for m in _TAG_RE.finditer(text):
        if m.start() > pos:
            for ch in text[pos:m.start()]:
                tokens.append(("char", ch))
        raw = m.group(0)
        tokens.append(("entity" if raw.startswith("&") else "tag", raw))
        pos = m.end()
    if pos < len(text):
        for ch in text[pos:]:
            tokens.append(("char", ch))

    chunks: list[str] = []
    cur_parts: list[str] = []
    cur_len = 0

    def _suffix(stack: list[tuple[str, str]]) -> str:
        return "".join(f"</{name}>" for name, _ in reversed(stack))

    def _prefix(stack: list[tuple[str, str]]) -> str:
        return "".join(raw for _, raw in stack)

    for _kind, raw in tokens:
        joined_now = "".join(cur_parts)
        stack_now = _open_tag_stack(joined_now)
        close_overhead = sum(len(name) + 3 for name, _ in stack_now)
        if cur_parts and cur_len + len(raw) + close_overhead > limit:
            nl = joined_now.rfind("\n")
            prefix_len = len(_prefix(stack_now))
            if nl > prefix_len + 10:
                head = joined_now[:nl]
                tail = joined_now[nl + 1:]
                head_stack = _open_tag_stack(head)
                chunks.append(head + _suffix(head_stack))
                reopen = _prefix(head_stack)
                cur_parts = [reopen, tail] if reopen else [tail]
                cur_len = len(reopen) + len(tail)
            else:
                chunks.append(joined_now + _suffix(stack_now))
                reopen = _prefix(stack_now)
                cur_parts = [reopen] if reopen else []
                cur_len = len(reopen)
        cur_parts.append(raw)
        cur_len += len(raw)

    if cur_parts:
        joined_end = "".join(cur_parts)
        chunks.append(joined_end + _suffix(_open_tag_stack(joined_end)))
    return [c for c in chunks if c]


def _reply_html_chunks(bot: Any, m: Any, html_text: str) -> None:
    for chunk in split_html_message(html_text, TELEGRAM_SAFE_LIMIT):
        bot.reply_to(m, chunk, parse_mode="HTML")

ANALYTICS_COMMANDS = [
    ("daily_report", "Show the latest Daily Channel Management Report"),
    ("analytics", "Show overall or platform analytics (/analytics [tiktok|youtube|facebook])"),
    ("insights", "Show recent AI insights (facts vs hypotheses)"),
    ("ai_actions", "Show executed and pending AI actions"),
    ("action_history", "Show historical AI action audit trail"),
    ("strategy_status", "Show current content strategy status (read-only)"),
]


def register_analytics_handlers(
    bot: Any,
    service: AnalyticsService,
    is_admin_fn: Callable[[Any], bool],
    strategy_scheduler: ContentStrategyScheduler | None = None,
    profile_name: str = "",
) -> None:
    """Registers upgraded analytics & management commands on an existing TeleBot instance."""

    def _guard(m: Any) -> bool:
        if not is_admin_fn(m.from_user):
            bot.reply_to(m, "Only administrators can access analytics management commands.")
            return False
        return True

    def _arg(m: Any) -> str:
        return (m.text or "").partition(" ")[2].strip().lower()

    @bot.message_handler(commands=["daily_report"])
    def _daily_report(m: Any) -> None:
        if not _guard(m):
            return
        rep = service.store.get_latest_daily_report()
        if not rep:
            bot.reply_to(m, "No daily management report generated yet.")
            return
        _reply_html_chunks(bot, m, rep["report_html"])

    @bot.message_handler(commands=["analytics"])
    def _analytics(m: Any) -> None:
        if not _guard(m):
            return
        arg = _arg(m)
        if arg in ("tiktok", "youtube", "facebook", "fanpage"):
            txt = service.platform_summary_text(arg)
        elif not arg:
            txt = "\n\n".join(service.platform_summary_text(p) for p in ("tiktok", "youtube", "fanpage"))
        else:
            txt = "Usage: /analytics [tiktok|youtube|facebook]"
        _reply_html_chunks(bot, m, html.escape(txt))

    @bot.message_handler(commands=["insights"])
    def _insights(m: Any) -> None:
        if not _guard(m):
            return
        rows = service.store.list_insights(limit=10)
        if not rows:
            bot.reply_to(m, "No AI insights recorded yet.")
            return
        lines = []
        for r in rows:
            kind = "Hypothesis" if r["is_hypothesis"] else "Fact"
            lines.append(f"• [{kind}/{r['confidence']}] {r['observation']}\n  → {r['recommendation']}")
        _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

    @bot.message_handler(commands=["ai_actions"])
    def _ai_actions(m: Any) -> None:
        if not _guard(m):
            return
        pending = service.store.list_actions(status="planned", limit=10)
        executed = service.store.list_actions(status="executed", limit=5)
        rows = pending + executed
        if not rows:
            bot.reply_to(m, "No pending or executed AI actions yet.")
            return
        lines = [f"#{a['id']} [{a['execution_status']}] {a['action_type']}: {a['description'][:100]}" for a in rows]
        _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

    @bot.message_handler(commands=["action_history"])
    def _action_history(m: Any) -> None:
        if not _guard(m):
            return
        rows = service.store.list_actions(limit=20)
        if not rows:
            bot.reply_to(m, "AI action history is empty.")
            return
        lines = [
            f"#{a['id']} {a['created_at']} [{a['execution_status']}] {a['action_type']}: {a['description'][:90]}"
            for a in rows
        ]
        _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

    @bot.message_handler(commands=["strategy_status"])
    def _strategy_status(m: Any) -> None:
        if not _guard(m):
            return
        if not strategy_scheduler:
            bot.reply_to(m, "Content strategy scheduler is not wired yet (disabled by default).")
            return
        cfg = strategy_scheduler.get_config()
        today = strategy_scheduler.get_today_job(profile_name) if profile_name else None
        status = "enabled" if cfg.get("enabled") else "disabled"
        msg = (
            f"Content Strategy: {status}\n"
            f"Rotation: {' -> '.join(cfg.get('rotation') or [])} (start={cfg.get('rotation_start_date')})\n"
            f"Today job: {today['category']} / gen={today['status']} / pub={today['publish_status']}"
            if today else
            f"Content Strategy: {status}\n"
            f"Rotation: {' -> '.join(cfg.get('rotation') or [])} (start={cfg.get('rotation_start_date')})\n"
            f"Today job: none"
        )
        _reply_html_chunks(bot, m, html.escape(msg))
