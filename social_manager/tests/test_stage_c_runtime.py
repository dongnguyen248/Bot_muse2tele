# -*- coding: utf-8 -*-
"""Stage C integration tests — Runtime wiring, /health diagnostics, and duplicate guards."""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace

from social_manager.channel_manager_telegram import (
    CHANNEL_MANAGER_COMMANDS,
    PUBLISHING_COMMANDS,
    SOURCE_COMMANDS,
    DailyManagementReportScheduler,
    load_channel_manager_config,
    register_channel_manager_handlers,
)
from social_manager.telegram_ui import SOCIAL_COMMANDS
from social_manager.unified_orchestrator import UnifiedChannelManager


def _make_fake_bot():
    registrations: list[str] = []
    handlers: dict[str, object] = {}
    replies: list[str] = []

    class FakeBot:
        def message_handler(self, commands=None, **_kw):
            def deco(fn):
                for c in (commands or []):
                    registrations.append(c)
                    handlers[c] = fn
                return fn
            return deco

        def callback_query_handler(self, **_kw):
            return lambda fn: fn

        def reply_to(self, _m, text, **_kw):
            replies.append(text)

    types_mod = SimpleNamespace(
        InlineKeyboardMarkup=lambda: SimpleNamespace(row=lambda *a: None),
        InlineKeyboardButton=lambda text, callback_data="": (text, callback_data),
    )
    return FakeBot(), registrations, handlers, replies, types_mod


def test_stage_c_registration_no_duplicate_nguon_or_help(tmp_path: Path):
    um = UnifiedChannelManager(db_path=tmp_path / "sc.db", social_data_dir=tmp_path)
    bot, regs, handlers, _replies, types_mod = _make_fake_bot()

    # Simulate muse_telebot.py already owning /nguon and /help
    @bot.message_handler(commands=["nguon", "help"])
    def _legacy(_m):
        pass

    register_channel_manager_handlers(
        bot,
        orch=um.social,
        strategy=um.strategy,
        analytics=um.analytics,
        is_admin_fn=lambda u: u.id == 1,
        types_mod=types_mod,
        config=load_channel_manager_config(),
        source_manager=um.sources,
        publishing_manager=um.publisher,
        include_social_base=True,
        register_help_alias=False,
        register_source_primary=False,
    )

    assert len(regs) == len(set(regs)), f"Duplicate commands found: {regs}"
    for name, _ in CHANNEL_MANAGER_COMMANDS:
        assert name in handlers
    for name, _ in SOURCE_COMMANDS:
        assert name in handlers
    for name in ("publishing_pending", "publishing_status", "publishing_resolve"):
        assert name in handlers
    assert "growth_report" in handlers
    assert "cm_help" in handlers


def test_stage_c_health_readonly_and_rich_diagnostics(tmp_path: Path):
    db = tmp_path / "health.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path)
    um.publisher.ensure_job("c1", "tiktok", profile="Lieu Nhu Yen")
    um.social.store.claim_daily_report_delivery("daily_mgmt:2026-12-23:Asia/Ho_Chi_Minh", total_chunks=1)
    um.social.store.update_daily_report_progress("daily_mgmt:2026-12-23:Asia/Ho_Chi_Minh", chunks_sent=1, total_chunks=1, status="sent")

    bot, _regs, handlers, replies, types_mod = _make_fake_bot()
    register_channel_manager_handlers(
        bot,
        orch=um.social,
        strategy=um.strategy,
        analytics=um.analytics,
        is_admin_fn=lambda u: u.id == 1,
        types_mod=types_mod,
        config=load_channel_manager_config(),
        source_manager=um.sources,
        publishing_manager=um.publisher,
        register_source_primary=False,
    )

    handlers["health"](SimpleNamespace(text="/health", from_user=SimpleNamespace(id=1)))
    txt = replies[-1]
    assert "Health: OK" in txt
    assert "SQLite integrity: ok" in txt
    assert "Orchestrator owner: legacy" in txt
    assert "daily_mgmt:2026-12-23:Asia/Ho_Chi_Minh" in txt
    assert "pending" in txt
    # Read-only guarantee: job stays pending and owner stays legacy
    assert um.publisher.get_job("pub:c1:tiktok")["status"] == "pending"
    assert um.get_owner() == "legacy"


def test_stage_c_command_exception_does_not_crash_bot(tmp_path: Path):
    um = UnifiedChannelManager(db_path=tmp_path / "err.db", social_data_dir=tmp_path)
    bot, _regs, handlers, replies, types_mod = _make_fake_bot()
    register_channel_manager_handlers(
        bot,
        orch=um.social,
        strategy=um.strategy,
        analytics=um.analytics,
        is_admin_fn=lambda u: u.id == 1,
        types_mod=types_mod,
        source_manager=um.sources,
        publishing_manager=um.publisher,
        register_source_primary=False,
    )
    um.analytics.store.get_latest_daily_report = lambda: (_ for _ in ()).throw(RuntimeError("db hiccup"))
    handlers["daily_report"](SimpleNamespace(text="/daily_report", from_user=SimpleNamespace(id=1)))
    assert "lỗi nội bộ" in replies[-1]


def test_stage_c_muse_telebot_wiring_and_defaults():
    bot_src = (Path(__file__).resolve().parent.parent.parent / "muse_telebot" / "muse_telebot.py").read_text(encoding="utf-8")
    assert "register_channel_manager_handlers(" in bot_src
    assert "register_source_primary=False" in bot_src
    assert "register_help_alias=False" in bot_src
    assert "daily_mgmt_scheduler.stop(" in bot_src
    assert "if n not in (\"daily_report\", \"analytics\")" in bot_src
    assert "if n != \"nguon\"" in bot_src

    # Ensure SOCIAL_COMMANDS filtered + CHANNEL_MANAGER_COMMANDS + SOURCE_COMMANDS(non-nguon) have zero duplicates
    menu = (
        [n for n, _ in SOCIAL_COMMANDS if n not in ("daily_report", "analytics")]
        + [n for n, _ in CHANNEL_MANAGER_COMMANDS]
        + [n for n, _ in SOURCE_COMMANDS if n != "nguon"]
        + [n for n, _ in PUBLISHING_COMMANDS]
    )
    assert len(menu) == len(set(menu)), f"Duplicate COMMANDS menu entries: {menu}"
    for pub_cmd in ("publishing_pending", "publishing_status", "publishing_resolve"):
        assert pub_cmd in menu
    assert "profile_name=_resolve_cm_profile()" in bot_src
    assert "PUBLISHING_COMMANDS" in bot_src
    assert "DailyManagementReportScheduler failed to start" in bot_src

    # Scheduler disabled by default
    cfg = load_channel_manager_config()
    assert cfg["daily_report_scheduler_enabled"] is False
    assert cfg["analytics_enabled"] is False
    assert cfg["content_strategy_enabled"] is False
    assert cfg["video_automation_enabled"] is False
    # Scheduler does not start when disabled
    assert not re.search(r"daily_report_scheduler_enabled[\"']\s*:\s*True", bot_src)


def test_sc_m1_scheduler_loop_survives_transient_exception(tmp_path: Path):
    import threading
    import time

    um = UnifiedChannelManager(db_path=tmp_path / "sc_m1.db", social_data_dir=tmp_path)
    calls = []
    second_hit = threading.Event()

    sched = DailyManagementReportScheduler(
        um.analytics,
        um.social,
        lambda _c: True,
        config={"analytics_enabled": True, "daily_report_scheduler_enabled": True, "poll_interval_seconds": 5},
    )

    def flaky_run_once():
        calls.append(len(calls) + 1)
        if len(calls) == 1:
            raise RuntimeError("transient sqlite lock")
        second_hit.set()
        return {"status": "ok", "sent": False}

    sched.run_once = flaky_run_once  # type: ignore[method-assign]
    orig_wait = sched._stop_event.wait
    sched._stop_event.wait = lambda _t: orig_wait(0.02)  # type: ignore[method-assign]

    assert sched.start() is True
    assert sched.start() is False  # no duplicate thread
    assert second_hit.wait(timeout=3.0), f"Loop did not recover after transient error; calls={calls}"
    sched.stop(timeout=2.0)
    assert sched.is_running is False
    assert len(calls) >= 2


def test_sc_m2_profile_resolution_and_dashboard_lookup(tmp_path: Path):
    import json
    from datetime import datetime, timezone

    # Verify _resolve_cm_profile logic extracted directly from muse_telebot.py (no bot import side effects)
    bot_src = (Path(__file__).resolve().parent.parent.parent / "muse_telebot" / "muse_telebot.py").read_text(encoding="utf-8")
    m = re.search(r"(def _resolve_cm_profile\(.*?\n    return \"\"\n)", bot_src, re.S)
    assert m is not None
    ns = {
        "Path": Path,
        "json": json,
        "ROOT": tmp_path,
        "cm_config": {},
        "mapped_chats": lambda: [],
        "logger": SimpleNamespace(info=lambda *_a, **_k: None),
    }
    exec(m.group(1), ns)
    resolve = ns["_resolve_cm_profile"]

    # Missing config -> empty fallback
    assert resolve(cfg={}, post_map_path=tmp_path / "missing.json", mapped_chats_fn=lambda: []) == ""

    pm = tmp_path / "post_map.json"
    pm.write_text(json.dumps({"profiles": {"Zeta": {}, "Alpha": {}}}), encoding="utf-8")
    # Fallback to first sorted profile
    assert resolve(cfg={}, post_map_path=pm, mapped_chats_fn=lambda: []) == "Alpha"
    # Explicit valid profile wins
    assert resolve(cfg={"default_profile": "Zeta"}, post_map_path=pm, mapped_chats_fn=lambda: []) == "Zeta"
    # Invalid explicit profile falls back safely
    assert resolve(cfg={"default_profile": "NoSuch"}, post_map_path=pm, mapped_chats_fn=lambda: []) == "Alpha"

    # End-to-end /dashboard & /strategy_today use resolved profile with a deterministic clock
    from social_manager import content_strategy as cs

    fixed_now = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
    orig_now_vn = cs.now_vn
    cs_patch = orig_now_vn
    try:
        cs.now_vn = lambda now=None: orig_now_vn(fixed_now if now is None else now)
        um = UnifiedChannelManager(
            db_path=tmp_path / "sc_m2.db",
            social_data_dir=tmp_path,
            strategy_config={"enabled": True, "daily_window_hours": [0, 24], "rotation_start_date": "2026-12-23", "rotation": ["life_philosophy", "fitness"], "categories": {}},
        )
        um.strategy.enqueue_rotating_daily_job("Zeta", now=fixed_now)
        bot, _regs, handlers, replies, types_mod = _make_fake_bot()
        register_channel_manager_handlers(
            bot,
            orch=um.social,
            strategy=um.strategy,
            analytics=um.analytics,
            is_admin_fn=lambda u: u.id == 1,
            types_mod=types_mod,
            profile_name="Zeta",
            source_manager=um.sources,
            publishing_manager=um.publisher,
            register_source_primary=False,
        )
        handlers["dashboard"](SimpleNamespace(text="/dashboard", from_user=SimpleNamespace(id=1)))
        assert "life_philosophy" in replies[-1]
        handlers["strategy_today"](SimpleNamespace(text="/strategy_today", from_user=SimpleNamespace(id=1)))
        assert "life_philosophy" in replies[-1]
    finally:
        cs.now_vn = cs_patch
