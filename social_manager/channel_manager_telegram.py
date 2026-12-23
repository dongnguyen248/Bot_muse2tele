# -*- coding: utf-8 -*-
"""
PR4 — Unified Telegram Integration & Daily Management Report Scheduler
for the Autonomous AI Channel Manager.

Design guarantees:
- All feature flags are INDEPENDENT and `False` by default.
- Reuses existing Muse2Tele TeleBot, `is_admin_fn`, `ContentStrategyScheduler`,
  `AnalyticsService`, `SocialOrchestrator`, and `split_html_message()`.
- Zero duplicate bots, polling loops, or command handlers.
- Does NOT modify legacy `/thongke` (08:00 / 20:00) or `/help` in `muse_telebot.py`.
- `DailyManagementReportScheduler` starts at most once, shuts down cleanly,
  and persists idempotent report delivery keys in SQLite so restarts never send duplicates.
- Importing this module starts ZERO threads, timers, or network calls.
"""

from __future__ import annotations

import html
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

from .analytics import AnalyticsService
from .analytics_telegram import _reply_html_chunks, split_html_message
from .content_strategy import ContentStrategyScheduler
from .content_strategy_telegram import format_job_summary
from .orchestrator import SocialOrchestrator
from .telegram_ui import register_telegram_handlers

DEFAULT_TZ = "Asia/Ho_Chi_Minh"
DEFAULT_REPORT_TIME = "20:00"
DELIVERY_SETTING_KEY = "daily_mgmt_report_delivery"

CHANNEL_MANAGER_DEFAULT_CONFIG: dict[str, Any] = {
    "content_strategy_enabled": False,
    "video_automation_enabled": False,
    "analytics_enabled": False,
    "daily_report_scheduler_enabled": False,
    "timezone": DEFAULT_TZ,
    "report_time": DEFAULT_REPORT_TIME,
    "poll_interval_seconds": 30,
}

CHANNEL_MANAGER_COMMANDS: list[tuple[str, str]] = [
    ("dashboard", "Overall AI Channel Manager status"),
    ("strategy_today", "Today's content category and strategy"),
    ("strategy_history", "Content strategy history"),
    ("strategy_status", "Strategy automation status"),
    ("content_status", "Current generation and publishing jobs"),
    ("content_history", "Recent content jobs and states"),
    ("content_retry", "Request safe retry (/content_retry <job_id>)"),
    ("content_resolve", "Resolve uncertain job (/content_resolve <job_id> <completed|failed|retry>)"),
    ("daily_report", "Full daily management report"),
    ("analytics", "Platform analytics (/analytics [tiktok|youtube|facebook])"),
    ("insights", "AI observations and hypotheses"),
    ("ai_actions", "Planned and pending AI actions"),
    ("action_history", "Executed and verified AI actions"),
    ("health", "Bot and module health"),
    ("cm_help", "AI Channel Manager command list and usage"),
]


def load_channel_manager_config(path: Path | str | None = None) -> dict[str, Any]:
    """
    Loads independent feature flags. Missing/corrupt config safely returns all `False`.
    Never silently enables one flag when another is enabled.
    """
    cfg = dict(CHANNEL_MANAGER_DEFAULT_CONFIG)
    if not path:
        return cfg
    p = Path(path)
    if not p.is_file():
        return cfg
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    for key in (
        "content_strategy_enabled",
        "video_automation_enabled",
        "analytics_enabled",
        "daily_report_scheduler_enabled",
    ):
        cfg[key] = bool(raw.get(key, False))
    if raw.get("timezone"):
        ZoneInfo(str(raw["timezone"]))  # validate timezone
        cfg["timezone"] = str(raw["timezone"])
    if raw.get("report_time"):
        cfg["report_time"] = str(raw["report_time"])
    if raw.get("poll_interval_seconds") is not None:
        cfg["poll_interval_seconds"] = max(5, int(raw["poll_interval_seconds"]))
    return cfg


def _parse_hhmm(value: str) -> tuple[int, int]:
    parts = (value or DEFAULT_REPORT_TIME).strip().split(":")
    if len(parts) != 2:
        raise ValueError(f"Invalid report_time '{value}'; expected HH:MM")
    h, m = int(parts[0]), int(parts[1])
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError(f"Invalid report_time '{value}'; hour 0-23, minute 0-59")
    return h, m


class DailyManagementReportScheduler:
    """
    Dedicated scheduler for the upgraded 8-section Daily Channel Management Report.
    Completely separate from legacy `/thongke` (08:00 / 20:00).
    - Disabled by default.
    - Starts at most once.
    - Shuts down cleanly.
    - Persists delivery state by idempotent `report_key` in SQLite (`settings`).
    """

    def __init__(
        self,
        analytics: AnalyticsService,
        orch: SocialOrchestrator,
        send_html_fn: Callable[[str], bool],
        config: dict[str, Any] | None = None,
    ) -> None:
        self.analytics = analytics
        self.orch = orch
        self.send_html_fn = send_html_fn
        self.config = dict(CHANNEL_MANAGER_DEFAULT_CONFIG)
        if config:
            self.config.update(config)
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False

    def is_enabled(self) -> bool:
        return bool(self.config.get("daily_report_scheduler_enabled", False)) and bool(
            self.config.get("analytics_enabled", False)
        )

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _delivery_log(self) -> dict[str, Any]:
        raw = self.orch.store.get_setting(DELIVERY_SETTING_KEY, {})
        return raw if isinstance(raw, dict) else {}

    def _save_delivery(self, report_key: str, entry: dict[str, Any]) -> None:
        log = self._delivery_log()
        log[report_key] = entry
        self.orch.store.set_setting(DELIVERY_SETTING_KEY, log)

    def run_once(self, now: datetime | None = None, *, force: bool = False) -> dict[str, Any]:
        """
        Checks schedule and delivers today's Daily Channel Management Report at most once.
        Safe to call repeatedly and across restarts.
        """
        if not force and not self.is_enabled():
            return {"status": "disabled", "sent": False}
        tz_name = str(self.config.get("timezone") or DEFAULT_TZ)
        tz = ZoneInfo(tz_name)
        cur = now.astimezone(tz) if (now and now.tzinfo) else (now.replace(tzinfo=tz) if now else datetime.now(tz))
        hh, mm = _parse_hhmm(str(self.config.get("report_time") or DEFAULT_REPORT_TIME))
        if not force and (cur.hour, cur.minute) < (hh, mm):
            return {"status": "not_due", "sent": False}

        report_date = cur.strftime("%Y-%m-%d")
        report_key = f"daily_mgmt:{report_date}:{tz_name}"
        existing = self._delivery_log().get(report_key)
        if isinstance(existing, dict) and existing.get("status") == "sent":
            return {"status": "already_sent", "sent": False, "report_key": report_key}

        try:
            rep, _created = self.analytics.build_daily_report(report_date=report_date, now=cur)
            chunks = split_html_message(rep["report_html"])
            ok = True
            for chunk in chunks:
                if not self.send_html_fn(chunk):
                    ok = False
                    break
            status = "sent" if ok else "failed"
            entry = {
                "report_key": report_key,
                "report_date": report_date,
                "timezone": tz_name,
                "status": status,
                "chunks": len(chunks),
                "updated_at": cur.isoformat(timespec="seconds"),
                "error": "" if ok else "send_html_fn returned False",
            }
            self._save_delivery(report_key, entry)
            return {**entry, "sent": ok}
        except Exception as exc:
            entry = {
                "report_key": report_key,
                "report_date": report_date,
                "timezone": tz_name,
                "status": "failed",
                "updated_at": cur.isoformat(timespec="seconds"),
                "error": str(exc)[:300],
            }
            self._save_delivery(report_key, entry)
            return {**entry, "sent": False}

    def start(self) -> bool:
        """Starts the background scheduler thread at most once. Returns False if disabled or already started."""
        with self._lock:
            if not self.is_enabled():
                return False
            if self._started:
                return False
            self._stop_event.clear()
            self._started = True
            self._thread = threading.Thread(target=self._loop, name="daily-mgmt-report-scheduler", daemon=True)
            self._thread.start()
            return True

    def _loop(self) -> None:
        interval = max(5, int(self.config.get("poll_interval_seconds") or 30))
        while not self._stop_event.is_set():
            self.run_once()
            self._stop_event.wait(interval)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)


def register_channel_manager_handlers(
    bot: Any,
    *,
    orch: SocialOrchestrator,
    strategy: ContentStrategyScheduler,
    analytics: AnalyticsService,
    is_admin_fn: Callable[[Any], bool],
    types_mod: Any,
    profile_name: str = "",
    config: dict[str, Any] | None = None,
    include_social_base: bool = True,
    register_help_alias: bool = False,
) -> list[str]:
    """
    Registers the single authoritative set of AI Channel Manager commands on an existing TeleBot.
    - When `include_social_base=True`, calls `register_telegram_handlers(..., include_analytics_legacy=False)`
      so `/analytics` and `/daily_report` have EXACTLY ONE handler.
    - Set `register_help_alias=False` inside `muse_telebot.py` because `muse_telebot.py` already owns `/help`.
    Returns the list of newly registered command names.
    """
    cfg = dict(CHANNEL_MANAGER_DEFAULT_CONFIG)
    if config:
        cfg.update(config)

    if include_social_base:
        register_telegram_handlers(bot, orch, is_admin_fn, types_mod, include_analytics_legacy=False)

    registered: list[str] = []

    def _guard(m: Any) -> bool:
        if not is_admin_fn(m.from_user):
            bot.reply_to(m, "Chỉ admin mới dùng được lệnh AI Channel Manager.")
            return False
        return True

    def _arg(m: Any) -> str:
        return (m.text or "").partition(" ")[2].strip()

    def _cmd(names: list[str]):
        registered.extend(names)
        return bot.message_handler(commands=names)

    # ---------- Overview ----------

    @_cmd(["dashboard"])
    def _dashboard(m: Any) -> None:
        if not _guard(m):
            return
        today = strategy.get_today_job(profile_name) if profile_name else None
        latest_rep = analytics.store.get_latest_daily_report()
        pending_actions = len(analytics.store.list_actions(status="planned", limit=100))
        lines = [
            "🤖 <b>AI CHANNEL MANAGER DASHBOARD</b>",
            f"• Strategy automation: <code>{cfg['content_strategy_enabled']}</code>",
            f"• Video automation: <code>{cfg['video_automation_enabled']}</code>",
            f"• Analytics enabled: <code>{cfg['analytics_enabled']}</code>",
            f"• Report scheduler: <code>{cfg['daily_report_scheduler_enabled']}</code> ({html.escape(cfg['report_time'])} {html.escape(cfg['timezone'])})",
            f"• Pending AI actions: {pending_actions}",
            (
                f"• Today job: {html.escape(today['category'])} | gen=<code>{today['status']}</code> | pub=<code>{today['publish_status']}</code>"
                if today else "• Today job: none"
            ),
            (
                f"• Latest daily report: {html.escape(latest_rep['report_date'])} ({html.escape(latest_rep['overall_status'])})"
                if latest_rep else "• Latest daily report: none"
            ),
        ]
        _reply_html_chunks(bot, m, "\n".join(lines))

    @_cmd(["strategy_today"])
    def _strategy_today(m: Any) -> None:
        if not _guard(m):
            return
        job = strategy.get_today_job(profile_name) if profile_name else None
        if not job:
            bot.reply_to(m, "Hôm nay chưa có job chiến lược nội dung nào.")
            return
        _reply_html_chunks(bot, m, format_job_summary(job))

    @_cmd(["strategy_history"])
    def _strategy_history(m: Any) -> None:
        if not _guard(m):
            return
        jobs = strategy.list_jobs(limit=10)
        if not jobs:
            bot.reply_to(m, "Chưa có lịch sử chiến lược nội dung.")
            return
        lines = [
            f"#{j['id']} {j['day']} [{j['category']}] gen={j['status']} qa={j['qa_status']} pub={j['publish_status']}"
            for j in jobs
        ]
        _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

    @_cmd(["strategy_status"])
    def _strategy_status(m: Any) -> None:
        if not _guard(m):
            return
        scfg = strategy.get_config()
        today = strategy.get_today_job(profile_name) if profile_name else None
        txt = (
            f"Content Strategy: {'enabled' if scfg.get('enabled') else 'disabled'}\n"
            f"Rotation: {' -> '.join(scfg.get('rotation') or [])} (start={scfg.get('rotation_start_date')})\n"
            f"Today: {today['category']} / gen={today['status']} / pub={today['publish_status']}"
            if today else
            f"Content Strategy: {'enabled' if scfg.get('enabled') else 'disabled'}\n"
            f"Rotation: {' -> '.join(scfg.get('rotation') or [])} (start={scfg.get('rotation_start_date')})\n"
            f"Today: none"
        )
        _reply_html_chunks(bot, m, html.escape(txt))

    # ---------- Content Automation ----------

    @_cmd(["content_status"])
    def _content_status(m: Any) -> None:
        if not _guard(m):
            return
        active = [j for j in strategy.list_jobs(limit=20) if j["status"] in ("pending", "running", "dispatched", "uncertain") or j["publish_status"] in ("publishing", "publish_failed", "publish_uncertain")]
        if not active:
            bot.reply_to(m, "Không có job tạo video hoặc đăng bài nào đang chờ / gặp lỗi.")
            return
        lines = [
            f"#{j['id']} {j['day']} [{j['category']}] gen={j['status']} qa={j['qa_status']} pub={j['publish_status']}"
            for j in active[:10]
        ]
        _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

    @_cmd(["content_history"])
    def _content_history(m: Any) -> None:
        if not _guard(m):
            return
        jobs = strategy.list_jobs(limit=15)
        if not jobs:
            bot.reply_to(m, "Chưa có lịch sử job tạo nội dung.")
            return
        lines = [
            f"#{j['id']} {j['day']} [{j['category']}] gen={j['status']} qa={j['qa_status']} pub={j['publish_status']}"
            for j in jobs
        ]
        _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

    @_cmd(["content_retry"])
    def _content_retry(m: Any) -> None:
        if not _guard(m):
            return
        try:
            jid = int(_arg(m))
        except ValueError:
            bot.reply_to(m, "Cú pháp: <code>/content_retry &lt;job_id&gt;</code>", parse_mode="HTML")
            return
        res = strategy.retry_failed_generation(jid)
        if not res:
            bot.reply_to(m, "Chỉ thử lại được job đang ở trạng thái <code>failed</code>.", parse_mode="HTML")
            return
        orch.store.log_audit(str(m.from_user.id), "content_retry", profile_name, {"job_id": jid})
        bot.reply_to(m, f"✅ Đã đưa job #{jid} về <code>pending</code>.", parse_mode="HTML")

    @_cmd(["content_resolve"])
    def _content_resolve(m: Any) -> None:
        if not _guard(m):
            return
        parts = _arg(m).split()
        if len(parts) < 2 or parts[1] not in ("completed", "failed", "retry"):
            bot.reply_to(m, "Cú pháp: <code>/content_resolve &lt;job_id&gt; &lt;completed|failed|retry&gt;</code>", parse_mode="HTML")
            return
        try:
            jid = int(parts[0])
        except ValueError:
            bot.reply_to(m, "job_id phải là số nguyên.")
            return
        res = strategy.resolve_uncertain(jid, parts[1])
        if not res:
            bot.reply_to(m, f"Không tìm thấy job #{jid}.")
            return
        orch.store.log_audit(str(m.from_user.id), "content_resolve", profile_name, {"job_id": jid, "outcome": parts[1]})
        bot.reply_to(m, f"✅ Job #{jid} đã chuyển sang <code>{res['status']}</code>.", parse_mode="HTML")

    # ---------- Analytics (single authoritative owner of /daily_report & /analytics) ----------

    @_cmd(["daily_report"])
    def _daily_report(m: Any) -> None:
        if not _guard(m):
            return
        rep = analytics.store.get_latest_daily_report()
        if not rep:
            bot.reply_to(m, "Chưa có báo cáo quản trị hằng ngày nào.")
            return
        _reply_html_chunks(bot, m, rep["report_html"])

    @_cmd(["analytics"])
    def _analytics(m: Any) -> None:
        if not _guard(m):
            return
        arg = _arg(m).lower()
        if arg in ("tiktok", "youtube", "facebook", "fanpage"):
            txt = analytics.platform_summary_text(arg)
        elif not arg:
            txt = "\n\n".join(analytics.platform_summary_text(p) for p in ("tiktok", "youtube", "fanpage"))
        else:
            txt = "Cú pháp: /analytics [tiktok|youtube|facebook]"
        _reply_html_chunks(bot, m, html.escape(txt))

    @_cmd(["insights"])
    def _insights(m: Any) -> None:
        if not _guard(m):
            return
        rows = analytics.store.list_insights(limit=10)
        if not rows:
            bot.reply_to(m, "Chưa có AI insight nào.")
            return
        lines = [
            f"• [{'Hypothesis' if r['is_hypothesis'] else 'Fact'}/{r['confidence']}] {r['observation']}\n  → {r['recommendation']}"
            for r in rows
        ]
        _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

    @_cmd(["ai_actions"])
    def _ai_actions(m: Any) -> None:
        if not _guard(m):
            return
        rows = analytics.store.list_actions(status="planned", limit=15)
        if not rows:
            bot.reply_to(m, "Không có hành động AI nào đang chờ.")
            return
        lines = [f"#{a['id']} [{a['execution_status']}] {a['action_type']}: {a['description'][:100]}" for a in rows]
        _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

    @_cmd(["action_history"])
    def _action_history(m: Any) -> None:
        if not _guard(m):
            return
        rows = [a for a in analytics.store.list_actions(limit=30) if a["execution_status"] in ("executed", "verified", "failed", "cancelled")]
        if not rows:
            bot.reply_to(m, "Chưa có lịch sử hành động AI đã thực thi.")
            return
        lines = [f"#{a['id']} [{a['execution_status']}] {a['action_type']}: {a['execution_result'][:80] or a['description'][:80]}" for a in rows]
        _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

    # ---------- Operations ----------

    @_cmd(["health"])
    def _health(m: Any) -> None:
        if not _guard(m):
            return
        global_paused = orch.policy.is_global_paused()
        scfg = strategy.get_config()
        txt = (
            "Health: OK\n"
            f"• Social global paused: {global_paused}\n"
            f"• Strategy config enabled: {scfg.get('enabled')}\n"
            f"• Analytics enabled: {cfg['analytics_enabled']}\n"
            f"• Report scheduler enabled: {cfg['daily_report_scheduler_enabled']}"
        )
        _reply_html_chunks(bot, m, html.escape(txt))

    help_names = ["cm_help", "help"] if register_help_alias else ["cm_help"]

    @_cmd(help_names)
    def _cm_help(m: Any) -> None:
        if not _guard(m):
            return
        lines = ["<b>AI Channel Manager Commands</b>"]
        for name, desc in CHANNEL_MANAGER_COMMANDS:
            lines.append(f"• <code>/{name}</code> — {html.escape(desc)}")
        _reply_html_chunks(bot, m, "\n".join(lines))

    return registered
