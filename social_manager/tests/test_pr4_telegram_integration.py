# -*- coding: utf-8 -*-
"""PR4 tests — Unified Telegram Integration & Daily Management Report Scheduler."""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from social_manager.analytics import AnalyticsService
from social_manager.channel_manager_telegram import (
    CHANNEL_MANAGER_COMMANDS,
    DailyManagementReportScheduler,
    load_channel_manager_config,
    register_channel_manager_handlers,
)
from social_manager.content_strategy import ContentStrategyScheduler
from social_manager.orchestrator import SocialOrchestrator


def _make_fake_bot():
    registrations: list[str] = []
    handlers: dict[str, object] = {}
    replies: list[tuple[str, str]] = []

    class FakeBot:
        def message_handler(self, commands=None, **_kw):
            def deco(fn):
                for c in (commands or []):
                    registrations.append(c)
                    handlers[c] = fn
                return fn
            return deco

        def callback_query_handler(self, **_kw):
            def deco(fn):
                return fn
            return deco

        def reply_to(self, m, text, **_kw):
            replies.append((m.text, text))

    types_mod = SimpleNamespace(
        InlineKeyboardMarkup=lambda: SimpleNamespace(row=lambda *a: None),
        InlineKeyboardButton=lambda text, callback_data="": (text, callback_data),
    )
    return FakeBot(), registrations, handlers, replies, types_mod


def _msg(text: str, user_id: int = 1):
    return SimpleNamespace(text=text, from_user=SimpleNamespace(id=user_id))


def test_feature_flags_independent_and_disabled_by_default(tmp_path: Path):
    before_threads = threading.active_count()
    default_cfg = load_channel_manager_config()
    assert default_cfg["content_strategy_enabled"] is False
    assert default_cfg["video_automation_enabled"] is False
    assert default_cfg["analytics_enabled"] is False
    assert default_cfg["daily_report_scheduler_enabled"] is False
    assert default_cfg["timezone"] == "Asia/Ho_Chi_Minh"
    assert default_cfg["report_time"] == "20:00"
    assert threading.active_count() == before_threads

    # Enabling one flag must NOT silently enable any other flag
    cfg_file = tmp_path / "cm.json"
    cfg_file.write_text(json.dumps({"analytics_enabled": True}), encoding="utf-8")
    loaded = load_channel_manager_config(cfg_file)
    assert loaded["analytics_enabled"] is True
    assert loaded["content_strategy_enabled"] is False
    assert loaded["video_automation_enabled"] is False
    assert loaded["daily_report_scheduler_enabled"] is False


def test_zero_duplicate_handlers_and_admin_guard(tmp_path: Path, monkeypatch):
    from social_manager import content_strategy as cs

    fixed_now = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
    orig_now_vn = cs.now_vn
    monkeypatch.setattr(cs, "now_vn", lambda now=None: orig_now_vn(fixed_now if now is None else now))

    db = tmp_path / "cm.db"
    orch = SocialOrchestrator(db_path=db, social_data_dir=tmp_path)
    strat = ContentStrategyScheduler(db_path=db, config={"enabled": True, "daily_window_hours": [0, 24], "rotation_start_date": "2026-12-23", "rotation": ["life_philosophy", "fitness"], "categories": {}})
    analytics = AnalyticsService(db_path=db, social_data_dir=tmp_path)
    job = strat.enqueue_rotating_daily_job("Lieu Nhu Yen", now=fixed_now)
    assert job is not None
    # Simulate an uncertain job
    strat.dispatch_next(lambda _j: (_ for _ in ()).throw(RuntimeError("timeout")))

    bot, regs, handlers, replies, types_mod = _make_fake_bot()
    register_channel_manager_handlers(
        bot,
        orch=orch,
        strategy=strat,
        analytics=analytics,
        is_admin_fn=lambda u: u.id == 1,
        types_mod=types_mod,
        profile_name="Lieu Nhu Yen",
        include_social_base=True,
        register_help_alias=False,
    )

    # Every command must have EXACTLY ONE registered handler (no /daily_report or /analytics overlap!)
    assert len(regs) == len(set(regs)), f"Duplicate commands found: {regs}"
    for name, _desc in CHANNEL_MANAGER_COMMANDS:
        assert name in handlers

    # Unauthorized user blocked & cannot mutate job state
    handlers["content_resolve"](_msg(f"/content_resolve {job['id']} failed", user_id=999))
    assert "Chỉ admin" in replies[-1][1]
    assert strat.get_today_job("Lieu Nhu Yen")["status"] == "uncertain"

    # Invalid arguments rejected cleanly
    handlers["content_retry"](_msg("/content_retry abc"))
    assert "Cú pháp" in replies[-1][1]
    handlers["content_resolve"](_msg(f"/content_resolve {job['id']} invalid_outcome"))
    assert "Cú pháp" in replies[-1][1]

    # Authorized commands work end-to-end
    handlers["dashboard"](_msg("/dashboard"))
    assert "AI CHANNEL MANAGER DASHBOARD" in replies[-1][1]
    handlers["strategy_today"](_msg("/strategy_today"))
    assert "uncertain" in replies[-1][1]
    handlers["strategy_history"](_msg("/strategy_history"))
    handlers["strategy_status"](_msg("/strategy_status"))
    handlers["content_status"](_msg("/content_status"))
    handlers["content_history"](_msg("/content_history"))
    handlers["health"](_msg("/health"))
    assert "Health: OK" in replies[-1][1]
    handlers["cm_help"](_msg("/cm_help"))
    assert "/dashboard" in replies[-1][1]

    # Owner resolves uncertain job -> audited
    handlers["content_resolve"](_msg(f"/content_resolve {job['id']} failed"))
    assert strat.get_today_job("Lieu Nhu Yen")["status"] == "failed"
    handlers["content_retry"](_msg(f"/content_retry {job['id']}"))
    assert strat.get_today_job("Lieu Nhu Yen")["status"] == "pending"


def test_daily_report_scheduler_disabled_once_and_restart_idempotent(tmp_path: Path):
    db = tmp_path / "sched.db"
    orch = SocialOrchestrator(db_path=db, social_data_dir=tmp_path)
    analytics = AnalyticsService(db_path=db, social_data_dir=tmp_path)
    sent_chunks: list[str] = []

    # 1) Disabled by default
    s_off = DailyManagementReportScheduler(analytics, orch, lambda c: (sent_chunks.append(c), True)[1])
    assert s_off.start() is False
    assert s_off.run_once(now=datetime(2026, 12, 23, 13, 30, tzinfo=timezone.utc))["status"] == "disabled"
    assert sent_chunks == []

    # 2) Enabled, respects 20:00 Asia/Ho_Chi_Minh (13:00 UTC)
    cfg = {
        "analytics_enabled": True,
        "daily_report_scheduler_enabled": True,
        "timezone": "Asia/Ho_Chi_Minh",
        "report_time": "20:00",
        "poll_interval_seconds": 60,
    }
    s1 = DailyManagementReportScheduler(analytics, orch, lambda c: (sent_chunks.append(c), True)[1], config=cfg)
    assert s1.run_once(now=datetime(2026, 12, 23, 12, 59, tzinfo=timezone.utc))["status"] == "not_due"
    res1 = s1.run_once(now=datetime(2026, 12, 23, 13, 0, tzinfo=timezone.utc))
    assert res1["status"] == "sent" and res1["sent"] is True
    first_count = len(sent_chunks)
    assert first_count >= 1

    # 3) Repeat call and simulated restart must NOT duplicate delivery
    s2 = DailyManagementReportScheduler(
        AnalyticsService(db_path=db, social_data_dir=tmp_path),
        SocialOrchestrator(db_path=db, social_data_dir=tmp_path),
        lambda c: (sent_chunks.append(c), True)[1],
        config=cfg,
    )
    res2 = s2.run_once(now=datetime(2026, 12, 23, 13, 5, tzinfo=timezone.utc))
    assert res2["status"] == "already_sent" and len(sent_chunks) == first_count

    # 4) Starts at most once & shuts down cleanly
    assert s1.start() is True
    assert s1.start() is False
    s1.stop(timeout=2.0)
    assert s1.is_running is False
