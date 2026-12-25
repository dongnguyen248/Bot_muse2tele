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
import logging
import re
import threading
import time
import weakref
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

ROOT_DIR = Path(__file__).resolve().parent.parent


def _data_freshness(last_checked_at: str, observed_at: datetime, stale_hours: float = 24.0) -> str:
    if not last_checked_at:
        return "unknown"
    try:
        txt = last_checked_at[:-1] + "+00:00" if last_checked_at.endswith("Z") else last_checked_at
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=observed_at.tzinfo)
        age_h = (observed_at - dt).total_seconds() / 3600.0
        if age_h < 0:
            return "fresh"
        return "stale" if age_h > stale_hours else "fresh"
    except ValueError:
        return "unknown"


def collect_shadow_health_warnings(
    *,
    db_path: Path | str,
    post_map_path: Path | str | None = None,
    bot_state_path: Path | str | None = None,
    configured_profiles: list[str] | None = None,
    online_profiles: set[str] | None = None,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """
    Phase 1B-2: Strictly read-only shadow health warnings.
    Never calls Muse, launches browser profiles, triggers quota checks, or blocks publishing.
    Every warning includes: observed_at, last_checked_at, data_freshness, source_of_evidence.
    """
    import sqlite3

    tz = ZoneInfo("Asia/Ho_Chi_Minh")
    obs_dt = (now.astimezone(tz) if (now and now.tzinfo) else (now.replace(tzinfo=tz) if now else datetime.now(tz)))
    obs_iso = obs_dt.isoformat(timespec="seconds")
    pm_path = Path(post_map_path) if post_map_path is not None else ROOT_DIR / "social_post" / "data" / "post_map.json"
    bs_path = Path(bot_state_path) if bot_state_path is not None else ROOT_DIR / "muse_telebot" / "muse_telebot_state.json"
    dbp = Path(db_path)
    warnings: list[dict[str, Any]] = []

    # 1. A1 topic-to-channel mismatch (read-only)
    if pm_path.is_file():
        try:
            pm = json.loads(pm_path.read_text(encoding="utf-8"))
            pm_mtime = datetime.fromtimestamp(pm_path.stat().st_mtime, tz).isoformat(timespec="seconds")
            routes = pm.get("routes") if isinstance(pm.get("routes"), dict) else {}
            ch_topics = pm.get("channel_topics") if isinstance(pm.get("channel_topics"), dict) else {}
            for rule in (pm.get("auto_rules") or []):
                if not isinstance(rule, dict) or not rule.get("on", False):
                    continue
                prof = str(rule.get("profile") or "")
                matches = [str(m).strip().lower() for m in (rule.get("match") or []) if str(m).strip()]
                prof_routes = routes.get(prof) if isinstance(routes.get(prof), dict) else {}
                for plat, ids in prof_routes.items():
                    for cid in (ids or []):
                        allowed = [str(t).strip().lower() for t in (ch_topics.get(f"{plat}:{cid}") or [])]
                        if allowed and matches and not any(m in allowed or m == "*" for m in matches):
                            warnings.append({
                                "code": "a1_topic_channel_mismatch",
                                "severity": "critical",
                                "message": f"Rule {rule.get('id')} ({prof}: {matches}) routes to {plat}:{cid} (allowed={allowed})",
                                "observed_at": obs_iso,
                                "last_checked_at": pm_mtime,
                                "data_freshness": _data_freshness(pm_mtime, obs_dt, stale_hours=72.0),
                                "source_of_evidence": str(pm_path),
                            })
        except Exception as exc:
            warnings.append({
                "code": "a1_check_unavailable",
                "severity": "warning",
                "message": f"Could not read post_map.json: {type(exc).__name__}",
                "observed_at": obs_iso,
                "last_checked_at": "",
                "data_freshness": "unknown",
                "source_of_evidence": str(pm_path),
            })

    # 2. /nguon JSON vs SQLite URL count mismatch (read-only)
    json_urls: int | None = None
    json_mtime = ""
    if bs_path.is_file():
        try:
            bs = json.loads(bs_path.read_text(encoding="utf-8"))
            json_mtime = datetime.fromtimestamp(bs_path.stat().st_mtime, tz).isoformat(timespec="seconds")
            refs = bs.get("reference_sources") if isinstance(bs.get("reference_sources"), dict) else {}
            json_urls = sum(len((v or {}).get("urls") or []) for v in refs.values() if isinstance(v, dict))
        except Exception:
            json_urls = None

    sqlite_urls: int | None = None
    quota_map: dict[str, dict[str, str]] = {}
    if dbp.is_file():
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{dbp}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "reference_sources" in tables:
                sqlite_urls = int(conn.execute("SELECT COUNT(*) FROM reference_sources").fetchone()[0])
            if "muse_quota_monitor_state" in tables:
                for qr in conn.execute("SELECT * FROM muse_quota_monitor_state").fetchall():
                    d = dict(qr)
                    p = str(d.get("profile") or "")
                    if p:
                        quota_map[p] = {
                            "status": str(d.get("status") or ""),
                            "evidence": str(d.get("evidence") or ""),
                            "last_checked_at": str(d.get("last_checked_at") or d.get("updated_at") or ""),
                        }
        except Exception:
            sqlite_urls = None
        finally:
            if conn is not None:
                conn.close()

    if json_urls is not None and sqlite_urls is not None and json_urls != sqlite_urls:
        warnings.append({
            "code": "nguon_split_brain",
            "severity": "warning",
            "message": f"/nguon mismatch: JSON has {json_urls} URLs vs SQLite reference_sources has {sqlite_urls} rows",
            "observed_at": obs_iso,
            "last_checked_at": json_mtime,
            "data_freshness": _data_freshness(json_mtime, obs_dt, stale_hours=48.0),
            "source_of_evidence": f"{bs_path} vs {dbp}#reference_sources",
        })

    # 3. Independent browser & quota health model (W1 / W2-A, read-only)
    profs = list(dict.fromkeys((configured_profiles or []) + list(quota_map.keys())))
    for prof in profs:
        q = quota_map.get(prof) or {}
        q_st = q.get("status", "").upper()
        q_at = q.get("last_checked_at", "")
        q_freshness = _data_freshness(q_at, obs_dt, stale_hours=24.0)

        if online_profiles is None:
            browser_status = "unknown"
        else:
            browser_status = "online" if prof in online_profiles else "offline"

        if q_st == "EXHAUSTED":
            quota_status = "exhausted"
        elif q_st == "CONFIRMED_AVAILABLE":
            quota_status = "confirmed_available"
        elif q_st == "SESSION_UNAVAILABLE":
            quota_status = "session_unavailable"
        else:
            quota_status = "unknown"

        # Compatibility classification field (kept for existing consumers)
        if browser_status == "offline":
            state = "profile_offline"
        else:
            state = quota_status

        # W1: Suppress warning ONLY when browser is positively ONLINE AND quota is
        # positively confirmed_available AND evidence is fresh.
        is_fresh_confirmed = (
            browser_status == "online"
            and quota_status == "confirmed_available"
            and q_freshness == "fresh"
        )
        if is_fresh_confirmed:
            continue

        if browser_status == "unknown" and quota_status == "confirmed_available" and q_freshness == "fresh":
            code = "profile_health:browser_unknown"
            severity = "info"
            msg = (
                f"Profile '{prof}' has fresh confirmed_available quota evidence, "
                f"but browser status is unknown (no reliable online snapshot)"
            )
        elif quota_status == "confirmed_available" and q_freshness != "fresh" and browser_status != "offline":
            code = "profile_health:confirmed_available_stale"
            severity = "warning"
            msg = (
                f"Profile '{prof}' has stale/unfresh confirmed_available quota evidence "
                f"(freshness={q_freshness}, last_checked_at={q_at or 'n/a'}); NOT currently confirmed "
                f"(browser={browser_status})"
            )
        else:
            code = f"profile_health:{state}"
            severity = (
                "warning"
                if (browser_status == "offline" or quota_status in ("exhausted", "session_unavailable"))
                else "info"
            )
            details = [f"browser={browser_status}", f"quota={quota_status}", f"freshness={q_freshness}"]
            if q_at:
                details.append(f"last_checked_at={q_at}")
            if q_st:
                details.append(f"raw={q_st}")
            msg = f"Profile '{prof}' classified as {state} ({', '.join(details)})"

        warnings.append({
            "code": code,
            "severity": severity,
            "profile": prof,
            "classification": state,
            "browser_status": browser_status,
            "quota_status": quota_status,
            "quota_data_freshness": q_freshness,
            "quota_last_checked_at": q_at,
            "message": msg,
            "observed_at": obs_iso,
            "last_checked_at": q_at,
            "data_freshness": q_freshness,
            "source_of_evidence": f"{dbp}#muse_quota_monitor_state",
        })

    return warnings

from .analytics import AnalyticsService
from .analytics_telegram import _reply_html_chunks, split_html_message
from .content_strategy import ContentStrategyScheduler
from .content_strategy_telegram import format_job_summary
from .orchestrator import SocialOrchestrator
from .publishing_manager import PublishingManager
from .source_manager import SourceManager, format_added_response, format_duplicate_response
from .telegram_ui import register_telegram_handlers

_URL_RE = re.compile(r"https?://[^\s<>\"']+", re.I)


def _extract_urls(text: str) -> list[str]:
    out: list[str] = []
    for raw in _URL_RE.findall(text or ""):
        u = raw.rstrip(".,);]")
        if u and u not in out:
            out.append(u)
    return out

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

SOURCE_COMMANDS: list[tuple[str, str]] = [
    ("nguon", "Add reference source URL with deduplication (/nguon <url>)"),
    ("nguon_list", "List saved reference sources (/nguon_list [platform])"),
    ("nguon_check", "Check source duplicate without inserting (/nguon_check <url>)"),
    ("nguon_stats", "Show reference source statistics"),
    ("nguon_delete", "Deactivate reference source (/nguon_delete <id>)"),
]

PUBLISHING_COMMANDS: list[tuple[str, str]] = [
    ("publishing_pending", "List stale or uncertain publishing jobs"),
    ("publishing_status", "Show status of a publishing job (/publishing_status <job_id>)"),
    ("publishing_resolve", "Resolve uncertain job (/publishing_resolve <job_id> <status> <evidence>)"),
]


_REG_LOCK = threading.Lock()
_BOT_REGISTERED_CMDS: "weakref.WeakKeyDictionary[Any, set[str]]" = weakref.WeakKeyDictionary()
_BOT_SOCIAL_REGISTERED: "weakref.WeakSet[Any]" = weakref.WeakSet()


def _strict_bool(value: Any) -> bool:
    """Strict boolean validation: rejects strings like 'false' or ints; fails closed to False."""
    return value is True


def load_channel_manager_config(path: Path | str | None = None) -> dict[str, Any]:
    """
    Loads independent feature flags. Missing/corrupt config safely returns all `False`.
    Never silently enables one flag when another is enabled.
    Boolean fields require actual JSON booleans (strings/ints fail closed to `False`).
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
        cfg[key] = _strict_bool(raw.get(key, False))
    if raw.get("timezone"):
        try:
            ZoneInfo(str(raw["timezone"]))
            cfg["timezone"] = str(raw["timezone"])
        except Exception:
            pass
    if raw.get("report_time"):
        try:
            _parse_hhmm(str(raw["report_time"]))
            cfg["report_time"] = str(raw["report_time"])
        except ValueError:
            pass
    if raw.get("poll_interval_seconds") is not None:
        try:
            cfg["poll_interval_seconds"] = max(5, int(raw["poll_interval_seconds"]))
        except (TypeError, ValueError):
            pass
    if isinstance(raw.get("default_profile"), str):
        cfg["default_profile"] = raw["default_profile"].strip()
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

    def _current_time(self, now: datetime | None = None) -> datetime:
        tz_name = str(self.config.get("timezone") or DEFAULT_TZ)
        tz = ZoneInfo(tz_name)
        if now is None:
            return datetime.now(tz)
        if now.tzinfo is None:
            return now.replace(tzinfo=tz)
        return now.astimezone(tz)

    def make_report_key(self, now: datetime | None = None) -> tuple[str, str, str]:
        tz_name = str(self.config.get("timezone") or DEFAULT_TZ)
        cur = self._current_time(now)
        report_date = cur.strftime("%Y-%m-%d")
        return f"daily_mgmt:{report_date}:{tz_name}", report_date, tz_name

    def run_once(self, now: datetime | None = None, *, force: bool = False) -> dict[str, Any]:
        """
        Atomically claims and delivers today's Daily Channel Management Report at most once.

        Delivery state machine (fail-closed):
        - `sending`: claim committed before first network call; NEVER auto-retried.
        - `sent`: all chunks confirmed sent; NEVER auto-retried.
        - `partial_failed`: >=1 chunk confirmed sent, later chunk confirmed rejected; NEVER auto-retried.
        - `uncertain`: Telegram exception (ambiguous outcome); NEVER auto-retried.
        - `failed`: confirmed rejection before any chunk was accepted; requires owner review before retry.

        Crash-window note:
        Telegram Bot API has no client-side idempotency key for standard messages. If a process
        crashes after Telegram accepts a chunk but before SQLite commits progress, the row remains
        `sending` and requires manual owner inspection rather than automatic retry.
        """
        if not force and not self.is_enabled():
            return {"status": "disabled", "sent": False}
        cur = self._current_time(now)
        hh, mm = _parse_hhmm(str(self.config.get("report_time") or DEFAULT_REPORT_TIME))
        if not force and (cur.hour, cur.minute) < (hh, mm):
            return {"status": "not_due", "sent": False}

        report_key, report_date, tz_name = self.make_report_key(cur)
        now_str = cur.isoformat(timespec="seconds")

        # Fast-path read before building report (does NOT claim yet)
        existing = self.orch.store.get_daily_report_delivery(report_key)
        if existing:
            return {
                **existing,
                "status": f"already_{existing['status']}" if existing["status"] == "sent" else existing["status"],
                "blocked": True,
                "sent": False,
            }

        rep, _created = self.analytics.build_daily_report(report_date=report_date, now=cur)
        chunks = split_html_message(rep["report_html"])
        total_chunks = len(chunks)

        # Atomic claim (BEGIN IMMEDIATE, committed BEFORE any Telegram network call)
        claimed, rec = self.orch.store.claim_daily_report_delivery(
            report_key=report_key,
            total_chunks=total_chunks,
            now_iso_str=now_str,
        )
        if not claimed:
            return {
                **rec,
                "status": f"already_{rec['status']}" if rec["status"] == "sent" else rec["status"],
                "blocked": True,
                "sent": False,
            }

        chunks_sent = 0
        for chunk in chunks:
            try:
                ok = bool(self.send_html_fn(chunk))
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"[:400]
                final = self.orch.store.update_daily_report_progress(
                    report_key,
                    chunks_sent=chunks_sent,
                    total_chunks=total_chunks,
                    status="uncertain",
                    error=err_msg,
                    now_iso_str=self._current_time().isoformat(timespec="seconds"),
                )
                return {**(final or rec), "sent": False}

            if not ok:
                fail_status = "partial_failed" if chunks_sent > 0 else "failed"
                final = self.orch.store.update_daily_report_progress(
                    report_key,
                    chunks_sent=chunks_sent,
                    total_chunks=total_chunks,
                    status=fail_status,
                    error=f"send_html_fn returned False on chunk {chunks_sent + 1}/{total_chunks}",
                    now_iso_str=self._current_time().isoformat(timespec="seconds"),
                )
                return {**(final or rec), "sent": False}

            chunks_sent += 1
            step_status = "sent" if chunks_sent >= total_chunks else "sending"
            rec = self.orch.store.update_daily_report_progress(
                report_key,
                chunks_sent=chunks_sent,
                total_chunks=total_chunks,
                status=step_status,
                now_iso_str=self._current_time().isoformat(timespec="seconds"),
            ) or rec

        # Edge case: 0 chunks
        if total_chunks == 0:
            rec = self.orch.store.update_daily_report_progress(
                report_key,
                chunks_sent=0,
                total_chunks=0,
                status="sent",
                now_iso_str=self._current_time().isoformat(timespec="seconds"),
            ) or rec

        return {**rec, "sent": rec.get("status") == "sent"}

    def start(self) -> bool:
        """
        One-shot lifecycle: starts the daemon background scheduler thread at most once per instance.
        Returns False if disabled, already started, or previously stopped.
        """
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
            try:
                self.run_once()
            except Exception:
                logger.exception("DailyManagementReportScheduler run_once failed; continuing on next interval.")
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
    source_manager: SourceManager | None = None,
    publishing_manager: PublishingManager | None = None,
    run_reference_fn: Callable[[], str] | None = None,
    online_profiles_fn: Callable[[], set[str] | None] | None = None,
    include_social_base: bool = True,
    register_help_alias: bool = False,
    register_source_primary: bool = True,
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

    with _REG_LOCK:
        done_cmds = _BOT_REGISTERED_CMDS.setdefault(bot, set())

        if include_social_base and bot not in _BOT_SOCIAL_REGISTERED:
            register_telegram_handlers(bot, orch, is_admin_fn, types_mod, include_analytics_legacy=False)
            _BOT_SOCIAL_REGISTERED.add(bot)

    registered: list[str] = []

    def _guard(m: Any) -> bool:
        if not is_admin_fn(m.from_user):
            logger.warning("Unauthorized Channel Manager command attempt: cmd=%s user=%s", (m.text or "").split(" ")[0], getattr(m.from_user, "id", "?"))
            bot.reply_to(m, "Chỉ admin mới dùng được lệnh AI Channel Manager.")
            return False
        return True

    def _arg(m: Any) -> str:
        return (m.text or "").partition(" ")[2].strip()

    def _cmd(names: list[str]):
        """Registers only command names not already registered on this bot instance (partial-failure safe)."""
        with _REG_LOCK:
            pending = [n for n in names if n not in done_cmds]

        def deco(fn: Callable[[Any], Any]):
            if not pending:
                return fn

            def _safe_fn(m: Any) -> Any:
                try:
                    return fn(m)
                except Exception:
                    logger.exception("Channel Manager command error: cmd=%s", pending[0])
                    try:
                        bot.reply_to(m, "Đã xảy ra lỗi nội bộ khi xử lý lệnh. Xem log để biết chi tiết.")
                    except Exception:
                        pass
                    return None

            wrapped = bot.message_handler(commands=pending)(_safe_fn)
            with _REG_LOCK:
                done_cmds.update(pending)
            registered.extend(pending)
            return wrapped

        return deco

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
        db_ok, db_msg = orch.store.db_integrity_ok()
        owner_val = orch.store.get_setting("orchestrator_owner", "legacy")
        epoch_val = orch.store.get_setting("orchestrator_epoch", 0)
        last_sent = orch.store.get_latest_daily_report_delivery(status="sent")
        last_any = orch.store.get_latest_daily_report_delivery()
        latest_rep = analytics.store.get_latest_daily_report()

        lines = [
            f"Health: {'OK' if db_ok else 'DEGRADED'}",
            f"• SQLite integrity: {db_msg}",
            f"• Orchestrator owner: {owner_val} (epoch={epoch_val})",
            f"• Social global paused: {global_paused}",
            f"• Strategy enabled: {bool(scfg.get('enabled'))}",
            f"• Video automation enabled: {bool(cfg.get('video_automation_enabled'))}",
            f"• Analytics enabled: {bool(cfg.get('analytics_enabled'))}",
            f"• Report scheduler enabled: {bool(cfg.get('daily_report_scheduler_enabled'))} ({cfg.get('report_time')} {cfg.get('timezone')})",
            f"• Last sent daily report: {last_sent['report_key'] if last_sent else 'none'}",
        ]
        if last_any and last_any["status"] != "sent":
            lines.append(f"• Latest delivery status: {last_any['report_key']} [{last_any['status']}]")
        if publishing_manager is not None:
            pjobs = publishing_manager.list_jobs(limit=200)
            counts: dict[str, int] = {}
            for pj in pjobs:
                counts[pj["status"]] = counts.get(pj["status"], 0) + 1
            lines.append(f"• Publishing queue: {counts or 'empty'}")
        if latest_rep and latest_rep.get("overall_status") == "Critical":
            lines.append(f"• Critical report alert: {latest_rep['report_date']} (check /daily_report)")
        try:
            cached_online: set[str] | None = online_profiles_fn() if online_profiles_fn is not None else None
            shadow_warnings = collect_shadow_health_warnings(
                db_path=orch.store.db_path,
                configured_profiles=list(cfg.get("muse_profiles") or []),
                online_profiles=cached_online,
            )
            if shadow_warnings:
                lines.append("• Shadow warnings (read-only):")
                for sw in shadow_warnings:
                    lines.append(
                        f"  - [{sw['severity']}] {sw['code']}: {sw['message']} "
                        f"(observed={sw['observed_at']}, checked={sw['last_checked_at'] or 'n/a'}, "
                        f"freshness={sw['data_freshness']}, src={sw['source_of_evidence']})"
                    )
        except Exception as exc:
            logger.exception("Shadow health warning collection failed inside /health.")
            lines.append(
                f"• shadow_observability_status=unavailable (reason={type(exc).__name__})"
            )
        _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

    help_names = ["cm_help", "help"] if register_help_alias else ["cm_help"]

    @_cmd(help_names)
    def _cm_help(m: Any) -> None:
        if not _guard(m):
            return
        lines = ["<b>AI Channel Manager Commands</b>"]
        all_cmds = CHANNEL_MANAGER_COMMANDS + (SOURCE_COMMANDS if source_manager is not None else [])
        for name, desc in all_cmds:
            lines.append(f"• <code>/{name}</code> — {html.escape(desc)}")
        _reply_html_chunks(bot, m, "\n".join(lines))

    # ---------- PR6 Reference Source Management (/nguon*) ----------

    if source_manager is not None:
        if register_source_primary:
            @_cmd(["nguon"])
            def _nguon(m: Any) -> None:
                if not _guard(m):
                    return
                arg = _arg(m)
                if not arg:
                    st = source_manager.stats()
                    _reply_html_chunks(
                        bot,
                        m,
                        html.escape(
                            f"Reference sources: active={st['active']}, inactive={st['inactive']}, usages={st['total_usages']}\n"
                            "Usage: /nguon <url...> | /nguon chay | /nguon_list | /nguon_check <url> | /nguon_stats | /nguon_delete <id>"
                        ),
                    )
                    return
                if arg.lower() == "chay":
                    if run_reference_fn is None:
                        bot.reply_to(m, "Bộ chạy nguồn tham khảo chưa được gắn.")
                        return
                    orch.store.log_audit(str(m.from_user.id), "nguon_chay", profile_name, {})
                    msg = str(run_reference_fn() or "Đã kích hoạt chạy nguồn tham khảo.")
                    _reply_html_chunks(bot, m, html.escape(msg))
                    return
                urls = _extract_urls(arg)
                if not urls:
                    _reply_html_chunks(bot, m, html.escape("ERROR: No valid http/https URL found."))
                    return
                replies_out: list[str] = []
                for u in urls:
                    res = source_manager.add_source(u)
                    if not res["ok"]:
                        status_tag = res.get("status") or "rejected"
                        replies_out.append(f"ERROR ({status_tag}): {u} — {res['error']}")
                    elif res["created"]:
                        orch.store.log_audit(str(m.from_user.id), "nguon_add", profile_name, {"source_id": res["source"]["id"]})
                        replies_out.append(format_added_response(res["source"]))
                    else:
                        replies_out.append(format_duplicate_response(res["source"], res["reason"]))
                _reply_html_chunks(bot, m, html.escape("\n\n".join(replies_out)))

        @_cmd(["nguon_list"])
        def _nguon_list(m: Any) -> None:
            if not _guard(m):
                return
            plat = _arg(m).lower()
            rows = source_manager.list_sources(platform=plat, limit=20)
            if not rows:
                bot.reply_to(m, "Chưa có nguồn tham khảo nào.")
                return
            lines = [f"#{r['id']} [{r['platform']}] {r['title'] or r['normalized_url']}" for r in rows]
            _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

        @_cmd(["nguon_check"])
        def _nguon_check(m: Any) -> None:
            if not _guard(m):
                return
            url = _arg(m)
            if not url:
                bot.reply_to(m, "Cú pháp: /nguon_check <url>")
                return
            res = source_manager.check_duplicate(url)
            if not res["valid"]:
                _reply_html_chunks(bot, m, html.escape(f"ERROR: Invalid or unsafe URL ({res['error']})."))
                return
            if res["duplicate"]:
                _reply_html_chunks(bot, m, html.escape(format_duplicate_response(res["source"], res["reason"])))
            else:
                _reply_html_chunks(bot, m, html.escape(f"OK: URL is new ({res['platform']}, {res['normalized_url']})."))

        @_cmd(["nguon_stats"])
        def _nguon_stats(m: Any) -> None:
            if not _guard(m):
                return
            st = source_manager.stats()
            txt = (
                f"Reference Sources Stats\n"
                f"• Total: {st['total']} (active={st['active']}, inactive={st['inactive']})\n"
                f"• By platform: {st['by_platform']}\n"
                f"• Total usages: {st['total_usages']}"
            )
            _reply_html_chunks(bot, m, html.escape(txt))

        @_cmd(["nguon_delete"])
        def _nguon_delete(m: Any) -> None:
            if not _guard(m):
                return
            try:
                sid = int(_arg(m))
            except ValueError:
                bot.reply_to(m, "Cú pháp: /nguon_delete <source_id>")
                return
            row = source_manager.deactivate_source(sid)
            if not row:
                bot.reply_to(m, f"Không tìm thấy nguồn #{sid}.")
                return
            orch.store.log_audit(str(m.from_user.id), "nguon_deactivate", profile_name, {"source_id": sid})
            bot.reply_to(m, f"✅ Đã tạm ngưng nguồn #{sid} (giữ lại lịch sử sử dụng).")

    # ---------- PR6-M3 Publishing reconciliation commands ----------

    if publishing_manager is not None:
        @_cmd(["publishing_pending"])
        def _pub_pending(m: Any) -> None:
            if not _guard(m):
                return
            rows = publishing_manager.find_stale_publishing_jobs(stale_after_seconds=0)
            if not rows:
                bot.reply_to(m, "Không có job đăng bài nào đang kẹt hoặc uncertain.")
                return
            lines = [f"{r['publishing_job_id']} [{r['status']}] attempts={r['attempt_count']} {r['error_message'][:80]}" for r in rows[:20]]
            _reply_html_chunks(bot, m, html.escape("\n".join(lines)))

        @_cmd(["publishing_status"])
        def _pub_status(m: Any) -> None:
            if not _guard(m):
                return
            jid = _arg(m)
            if not jid:
                bot.reply_to(m, "Cú pháp: /publishing_status <publishing_job_id>")
                return
            row = publishing_manager.get_job(jid)
            if not row:
                bot.reply_to(m, f"Không tìm thấy job {html.escape(jid)}.")
                return
            txt = (
                f"{row['publishing_job_id']}\n"
                f"• Platform: {row['platform']} | Status: {row['status']} | Attempts: {row['attempt_count']}\n"
                f"• URL: {row['published_url'] or 'N/A'}\n"
                f"• Error: {row['error_message'] or 'none'}"
            )
            _reply_html_chunks(bot, m, html.escape(txt))

        @_cmd(["publishing_resolve"])
        def _pub_resolve(m: Any) -> None:
            if not _guard(m):
                return
            parts = _arg(m).split(None, 2)
            if len(parts) < 3:
                bot.reply_to(m, "Cú pháp: /publishing_resolve <publishing_job_id> <uncertain|published|failed|pending> <evidence>")
                return
            jid, new_st, evidence = parts[0], parts[1].lower(), parts[2]
            pub_url = evidence if new_st == "published" and evidence.startswith("http") else ""
            try:
                updated = publishing_manager.reconcile_job(
                    jid,
                    new_st,
                    resolved_by=str(m.from_user.id),
                    evidence_note=evidence,
                    published_url=pub_url,
                )
            except ValueError as exc:
                _reply_html_chunks(bot, m, html.escape(f"ERROR: {exc}"))
                return
            if not updated:
                bot.reply_to(m, f"Không tìm thấy job {html.escape(jid)}.")
                return
            orch.store.log_audit(
                str(m.from_user.id),
                "publishing_resolve",
                profile_name,
                {"publishing_job_id": jid, "new_status": new_st},
            )
            _reply_html_chunks(bot, m, html.escape(f"OK: {jid} -> {updated['status']}"))

    return registered
