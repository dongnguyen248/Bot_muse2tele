# -*- coding: utf-8 -*-
"""
Opt-in Telegram management commands for Analytics & Daily Channel Management Report.
Reuses the existing Muse2Tele TeleBot and `is_admin_fn` (no second bot).
NOT auto-registered on import — must be explicitly wired after owner approval.
"""

from __future__ import annotations

import html
from typing import Any, Callable

from .analytics import AnalyticsService
from .content_strategy import ContentStrategyScheduler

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
        bot.reply_to(m, rep["report_html"][:3900], parse_mode="HTML")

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
        bot.reply_to(m, html.escape(txt)[:3900], parse_mode="HTML")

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
        bot.reply_to(m, html.escape("\n".join(lines))[:3900], parse_mode="HTML")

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
        bot.reply_to(m, html.escape("\n".join(lines))[:3900], parse_mode="HTML")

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
        bot.reply_to(m, html.escape("\n".join(lines))[:3900], parse_mode="HTML")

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
        bot.reply_to(m, html.escape(msg)[:3900], parse_mode="HTML")
