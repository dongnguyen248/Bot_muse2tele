# -*- coding: utf-8 -*-
"""PR5 regression tests — Scheduler Reliability & Telegram Integration Hardening."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from social_manager.analytics import AnalyticsService
from social_manager.channel_manager_telegram import (
    DailyManagementReportScheduler,
    load_channel_manager_config,
    register_channel_manager_handlers,
)
from social_manager.content_strategy import ContentStrategyScheduler
from social_manager.orchestrator import SocialOrchestrator
from social_manager.storage import SocialStore


def _enabled_cfg(**extra):
    cfg = {
        "analytics_enabled": True,
        "daily_report_scheduler_enabled": True,
        "timezone": "Asia/Ho_Chi_Minh",
        "report_time": "20:00",
        "poll_interval_seconds": 60,
    }
    cfg.update(extra)
    return cfg


def _make_fake_bot(fail_on_cmd: str = ""):
    registrations: list[str] = []

    class FakeBot:
        def message_handler(self, commands=None, **_kw):
            def deco(fn):
                for c in (commands or []):
                    if fail_on_cmd and c == fail_on_cmd:
                        raise RuntimeError(f"boom registering {c}")
                    registrations.append(c)
                return fn
            return deco

        def callback_query_handler(self, **_kw):
            return lambda fn: fn

        def reply_to(self, _m, _text, **_kw):
            pass

    types_mod = SimpleNamespace(
        InlineKeyboardMarkup=lambda: SimpleNamespace(row=lambda *a: None),
        InlineKeyboardButton=lambda text, callback_data="": (text, callback_data),
    )
    return FakeBot(), registrations, types_mod


# ---------------- Atomic claim & concurrency ----------------

def test_concurrent_threads_and_instances_send_only_once(tmp_path: Path):
    db = tmp_path / "pr5.db"
    sent_lock = threading.Lock()
    sent: list[str] = []
    barrier = threading.Barrier(2)

    def make_sched():
        orch = SocialOrchestrator(db_path=db, social_data_dir=tmp_path)
        ana = AnalyticsService(db_path=db, social_data_dir=tmp_path)

        def send_fn(chunk: str) -> bool:
            with sent_lock:
                sent.append(chunk)
            return True

        return DailyManagementReportScheduler(ana, orch, send_fn, config=_enabled_cfg())

    s1, s2 = make_sched(), make_sched()
    now = datetime(2026, 12, 23, 13, 5, tzinfo=timezone.utc)  # 20:05 VN
    results: list[dict] = []

    def worker(s):
        barrier.wait()
        results.append(s.run_once(now=now))

    t1 = threading.Thread(target=worker, args=(s1,))
    t2 = threading.Thread(target=worker, args=(s2,))
    t1.start()
    t2.start()
    t1.join(timeout=5)
    t2.join(timeout=5)

    assert sum(1 for r in results if r.get("sent") is True) == 1
    assert len(sent) == 1


@pytest.mark.parametrize("blocked_status", ["sent", "sending", "partial_failed", "uncertain"])
def test_existing_delivery_states_block_resending(tmp_path: Path, blocked_status: str):
    db = tmp_path / "pr5.db"
    orch = SocialOrchestrator(db_path=db, social_data_dir=tmp_path)
    ana = AnalyticsService(db_path=db, social_data_dir=tmp_path)
    sent: list[str] = []
    sched = DailyManagementReportScheduler(ana, orch, lambda c: (sent.append(c), True)[1], config=_enabled_cfg())

    now = datetime(2026, 12, 23, 13, 5, tzinfo=timezone.utc)
    key, _, _ = sched.make_report_key(now)
    claimed, _ = orch.store.claim_daily_report_delivery(key, total_chunks=2, now_iso_str=now.isoformat())
    assert claimed is True
    if blocked_status != "sending":
        orch.store.update_daily_report_progress(key, chunks_sent=1, total_chunks=2, status=blocked_status)

    res = sched.run_once(now=now)
    assert res["sent"] is False
    assert sent == []


def test_unrelated_delivery_records_preserved(tmp_path: Path):
    db = tmp_path / "pr5.db"
    store = SocialStore(db)
    store.claim_daily_report_delivery("daily_mgmt:2026-12-22:Asia/Ho_Chi_Minh", total_chunks=1)
    store.update_daily_report_progress("daily_mgmt:2026-12-22:Asia/Ho_Chi_Minh", chunks_sent=1, total_chunks=1, status="sent")
    store.claim_daily_report_delivery("daily_mgmt:2026-12-23:Asia/Ho_Chi_Minh", total_chunks=2)
    store.update_daily_report_progress("daily_mgmt:2026-12-23:Asia/Ho_Chi_Minh", chunks_sent=1, total_chunks=2, status="partial_failed")
    assert store.get_daily_report_delivery("daily_mgmt:2026-12-22:Asia/Ho_Chi_Minh")["status"] == "sent"
    assert store.get_daily_report_delivery("daily_mgmt:2026-12-23:Asia/Ho_Chi_Minh")["status"] == "partial_failed"


# ---------------- Crash & multi-chunk failure handling ----------------

def test_multi_chunk_partial_failed_and_ambiguous_uncertain(tmp_path: Path, monkeypatch):
    db = tmp_path / "pr5.db"
    orch = SocialOrchestrator(db_path=db, social_data_dir=tmp_path)
    ana = AnalyticsService(db_path=db, social_data_dir=tmp_path)
    monkeypatch.setattr(
        "social_manager.channel_manager_telegram.split_html_message",
        lambda _html: ["chunk-1", "chunk-2", "chunk-3"],
    )

    # 1) Chunk 1 succeeds, chunk 2 returns False -> partial_failed, chunks_sent=1, total_chunks=3
    calls1 = []

    def send_partial(c):
        calls1.append(c)
        return len(calls1) == 1

    s1 = DailyManagementReportScheduler(ana, orch, send_partial, config=_enabled_cfg())
    now1 = datetime(2026, 12, 23, 13, 5, tzinfo=timezone.utc)
    r1 = s1.run_once(now=now1)
    assert r1["status"] == "partial_failed" and r1["chunks_sent"] == 1 and r1["total_chunks"] == 3
    assert s1.run_once(now=now1)["sent"] is False  # never blindly retries
    assert len(calls1) == 2

    # 2) Ambiguous exception on chunk 1 -> uncertain, never auto-retried
    calls2 = []

    def send_boom(c):
        calls2.append(c)
        raise ConnectionError("reset after request")

    s2 = DailyManagementReportScheduler(ana, orch, send_boom, config=_enabled_cfg())
    now2 = datetime(2026, 12, 24, 13, 5, tzinfo=timezone.utc)
    r2 = s2.run_once(now=now2)
    assert r2["status"] == "uncertain" and r2["chunks_sent"] == 0 and r2["total_chunks"] == 3
    assert s2.run_once(now=now2)["sent"] is False
    assert len(calls2) == 1

    # 3) Confirmed False on chunk 1 -> failed
    s3 = DailyManagementReportScheduler(ana, orch, lambda _c: False, config=_enabled_cfg())
    now3 = datetime(2026, 12, 25, 13, 5, tzinfo=timezone.utc)
    r3 = s3.run_once(now=now3)
    assert r3["status"] == "failed" and r3["chunks_sent"] == 0 and r3["total_chunks"] == 3

    # 4) Conditional update cannot overwrite terminal `sent` state
    key4 = "daily_mgmt:2026-12-26:Asia/Ho_Chi_Minh"
    orch.store.claim_daily_report_delivery(key4, total_chunks=1)
    orch.store.update_daily_report_progress(key4, chunks_sent=1, total_chunks=1, status="sent")
    after = orch.store.update_daily_report_progress(key4, chunks_sent=0, total_chunks=1, status="failed", error="late")
    assert after["status"] == "sent" and after["chunks_sent"] == 1


# ---------------- Idempotent handler registration ----------------

def test_handler_registration_idempotent_and_partial_failure_safe(tmp_path: Path):
    db = tmp_path / "reg.db"
    orch = SocialOrchestrator(db_path=db, social_data_dir=tmp_path)
    strat = ContentStrategyScheduler(db_path=db)
    ana = AnalyticsService(db_path=db, social_data_dir=tmp_path)

    # Same bot registered twice -> zero duplicates
    bot1, regs1, types_mod = _make_fake_bot()
    kw = dict(orch=orch, strategy=strat, analytics=ana, is_admin_fn=lambda u: True, types_mod=types_mod, register_help_alias=False)
    register_channel_manager_handlers(bot1, **kw)
    count_first = len(regs1)
    register_channel_manager_handlers(bot1, **kw)
    assert len(regs1) == count_first == len(set(regs1))

    # Different bot registers independently
    bot2, regs2, _ = _make_fake_bot()
    register_channel_manager_handlers(bot2, **kw)
    assert len(regs2) == count_first

    # Partial failure partway through -> retry registers only missing commands, no duplicates
    bot3, regs3, _ = _make_fake_bot(fail_on_cmd="insights")
    with pytest.raises(RuntimeError, match="boom registering insights"):
        register_channel_manager_handlers(bot3, **kw)
    assert "dashboard" in regs3
    assert "insights" not in regs3

    # Retry on a now-healthy bot3 must NOT re-register `dashboard`
    def healthy_mh(commands=None, **_kw):
        def deco(fn):
            for c in (commands or []):
                regs3.append(c)
            return fn
        return deco

    bot3.message_handler = healthy_mh
    register_channel_manager_handlers(bot3, **kw)
    assert "insights" in regs3
    assert len(regs3) == len(set(regs3)), f"Duplicates after partial-failure retry: {regs3}"


# ---------------- SQLite busy_timeout & WAL ----------------

def test_social_store_busy_timeout_and_wal(tmp_path: Path):
    db = tmp_path / "wal.db"
    store = SocialStore(db)
    store.set_setting("k", {"v": 1})
    with store._conn() as conn:
        bt = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
        jm = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert bt == 15000
    assert str(jm).lower() == "wal"

    # Repeated init preserves existing data
    store2 = SocialStore(db)
    assert store2.get_setting("k") == {"v": 1}


# ---------------- Configuration strict boolean validation ----------------

def test_config_strict_booleans_and_malformed_json(tmp_path: Path):
    assert load_channel_manager_config(tmp_path / "missing.json")["daily_report_scheduler_enabled"] is False

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not json", encoding="utf-8")
    assert load_channel_manager_config(bad_json)["analytics_enabled"] is False

    str_bool = tmp_path / "str.json"
    str_bool.write_text(
        json.dumps({
            "content_strategy_enabled": "true",
            "video_automation_enabled": "false",
            "analytics_enabled": 1,
            "daily_report_scheduler_enabled": True,
            "report_time": "99:99",
            "timezone": "Invalid/Zone",
        }),
        encoding="utf-8",
    )
    cfg = load_channel_manager_config(str_bool)
    assert cfg["content_strategy_enabled"] is False
    assert cfg["video_automation_enabled"] is False
    assert cfg["analytics_enabled"] is False
    assert cfg["daily_report_scheduler_enabled"] is True
    assert cfg["report_time"] == "20:00"
    assert cfg["timezone"] == "Asia/Ho_Chi_Minh"


# ---------------- Timezone boundaries & one-shot lifecycle ----------------

def test_timezone_midnight_rollover_and_oneshot_lifecycle(tmp_path: Path):
    db = tmp_path / "tz.db"
    orch = SocialOrchestrator(db_path=db, social_data_dir=tmp_path)
    ana = AnalyticsService(db_path=db, social_data_dir=tmp_path)
    sched = DailyManagementReportScheduler(ana, orch, lambda _c: True, config=_enabled_cfg())

    # 2026-12-23 16:59 UTC == 2026-12-23 23:59 Asia/Ho_Chi_Minh
    k1, d1, tz1 = sched.make_report_key(datetime(2026, 12, 23, 16, 59, tzinfo=timezone.utc))
    # 2026-12-23 17:00 UTC == 2026-12-24 00:00 Asia/Ho_Chi_Minh
    k2, d2, tz2 = sched.make_report_key(datetime(2026, 12, 23, 17, 0, tzinfo=timezone.utc))
    assert d1 == "2026-12-23" and k1 == "daily_mgmt:2026-12-23:Asia/Ho_Chi_Minh" and tz1 == "Asia/Ho_Chi_Minh"
    assert d2 == "2026-12-24" and k2 == "daily_mgmt:2026-12-24:Asia/Ho_Chi_Minh" and tz2 == "Asia/Ho_Chi_Minh"

    # stop() before start() is safe
    sched.stop(timeout=1.0)
    assert sched.is_running is False
    # start() once -> second start() False -> stop() -> start() after stop() False (one-shot)
    assert sched.start() is True
    assert sched.start() is False
    sched.stop(timeout=2.0)
    sched.stop(timeout=1.0)
    assert sched.is_running is False
    assert sched.start() is False
