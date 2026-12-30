# -*- coding: utf-8 -*-
"""Stage D.21.2 tests — StageDOrchestratorLoop wiring for 24h read-only Muse quota reassessment."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from social_manager.quota_recovery import MuseQuotaRecoveryMonitor
from social_manager.unified_orchestrator import StageDOrchestratorLoop, UnifiedChannelManager


def test_orchestrator_tick_invokes_reassessment_with_24h_throttle_and_restart_persistence(tmp_path: Path):
    db = tmp_path / "d21_2.db"
    um = UnifiedChannelManager(
        db_path=db,
        social_data_dir=tmp_path,
        strategy_config={
            "enabled": False,
            "daily_window_hours": [0, 24],
            "rotation_start_date": "2026-12-23",
            "rotation": ["life_philosophy", "fitness"],
            "categories": {},
        },
    )
    um.set_owner("channel_manager", actor="test")

    sent = []
    mon = MuseQuotaRecoveryMonitor(db_path=db, notify_fn=lambda m: (sent.append(m), True)[1])
    calls = []

    def fake_snap(prof: str):
        calls.append(prof)
        if prof == "dacdong.na":
            return {"browser_running": False, "logged_in": False, "url": ""}
        return {
            "url": "https://muse.ai/",
            "logged_in": True,
            "banner_checked": True,
            "exhausted_banner": "You’ve reached your weekly video generation limit.",
        }

    cfg = {
        "content_strategy_enabled": False,
        "analytics_enabled": False,
        "muse_profiles": ["Lieu Nhu Yen", "dacdong.na"],
    }
    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config=cfg,
        quota_monitor=mon,
        quota_snapshot_fn=fake_snap,
        quota_reassess_interval_seconds=86400.0,
    )
    assert loop.quota_monitor is mon

    t1 = loop.tick(now=datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc))
    assert calls == ["Lieu Nhu Yen", "dacdong.na"]
    assert [r["status"] for r in t1["quota_reassessment"]] == ["EXHAUSTED", "SESSION_ERROR"]
    assert len(sent) == 2

    # Repeated tick within 24h -> skipped, NO browser inspection, NO notification spam
    t2 = loop.tick(now=datetime.now(timezone.utc))
    assert calls == ["Lieu Nhu Yen", "dacdong.na"]
    assert all(r["skipped"] is True and r["reason"] == "not_due" for r in t2["quota_reassessment"])
    assert len(sent) == 2

    # Simulated restart with fresh monitor & loop -> persistent 24h throttle survives restart
    mon2 = MuseQuotaRecoveryMonitor(db_path=db, notify_fn=lambda m: (sent.append(m), True)[1])
    loop2 = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config=cfg,
        quota_monitor=mon2,
        quota_snapshot_fn=fake_snap,
        quota_reassess_interval_seconds=86400.0,
    )
    t3 = loop2.tick(now=datetime.now(timezone.utc))
    assert calls == ["Lieu Nhu Yen", "dacdong.na"]
    assert all(r["skipped"] is True and r["reason"] == "not_due" for r in t3["quota_reassessment"])

    # After 25h -> eligible again
    t4 = loop2.tick(now=datetime.now(timezone.utc) + timedelta(hours=25))
    assert len(calls) == 4
    assert all(r["skipped"] is False for r in t4["quota_reassessment"])
    # Unchanged states -> NO duplicate notifications!
    assert len(sent) == 2


def test_quota_reassessment_exception_does_not_interrupt_orchestrator_or_publishing(tmp_path: Path):
    db = tmp_path / "d21_2_err.db"
    um = UnifiedChannelManager(
        db_path=db,
        social_data_dir=tmp_path,
        strategy_config={
            "enabled": True,
            "daily_window_hours": [0, 24],
            "rotation_start_date": "2026-12-23",
            "rotation": ["life_philosophy", "fitness"],
            "categories": {},
        },
    )
    um.set_owner("channel_manager", actor="test")

    class _BoomMonitor:
        def reassess_profiles(self, *_a, **_kw):
            raise RuntimeError("quota_db_locked")

    dispatched = []
    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True, "analytics_enabled": False, "muse_profiles": ["Lieu Nhu Yen"]},
        dispatch_fn=lambda j: (dispatched.append(j["job_key"]), True)[1],
        quota_monitor=_BoomMonitor(),
        quota_snapshot_fn=lambda _p: {"url": "https://muse.ai/"},
    )
    out = loop.tick(now=datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc))
    assert out["ran"] is True
    assert len(dispatched) == 1
    assert "quota_db_locked" in out["quota_reassessment_error"]


def test_orchestrator_start_is_idempotent_with_quota_wiring(tmp_path: Path):
    db = tmp_path / "d21_2_idem.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path)
    um.set_owner("channel_manager", actor="test")
    mon = MuseQuotaRecoveryMonitor(db_path=db)
    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": False, "analytics_enabled": False, "muse_profiles": ["Lieu Nhu Yen"]},
        interval_seconds=60.0,
        quota_monitor=mon,
        quota_snapshot_fn=lambda _p: {"browser_running": False, "logged_in": False, "url": ""},
    )
    assert loop.start() is True
    assert loop.start() is False
    loop.stop(timeout=3.0)
    assert loop.is_running is False


def test_stale_dispatch_sends_single_deduplicated_telegram_alert_after_2h(tmp_path: Path):
    import os
    from social_manager.muse_dispatch import MuseDispatchAdapter

    db = tmp_path / "stale_alert.db"
    qroot = tmp_path / "social_queue"
    (qroot / "Lieu Nhu Yen").mkdir(parents=True)

    um = UnifiedChannelManager(
        db_path=db,
        social_data_dir=tmp_path,
        strategy_config={
            "enabled": True,
            "daily_window_hours": [0, 24],
            "rotation_start_date": "2026-12-23",
            "rotation": ["life_philosophy", "fitness"],
            "categories": {},
        },
    )
    um.set_owner("channel_manager", actor="test")

    adapter = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"profile": p, "tg": "-1/424"},
        muse_send_fn=lambda _c, _p, **_kw: (True, "submitted"),
    )
    alerts = []
    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True, "analytics_enabled": False},
        dispatch_fn=adapter,
        video_queue_root=qroot,
        notify_fn=lambda m: (alerts.append(m), True)[1],
        stale_dispatch_alert_seconds=7200.0,
    )

    t0 = datetime.now(timezone.utc)
    loop.tick(now=t0)
    # 1 hour later -> NOT yet stale, no alert
    loop.tick(now=t0 + timedelta(hours=1))
    assert alerts == []

    # Force dispatched_at to 3h ago -> sends EXACTLY ONE alert
    with um.strategy._immediate_tx() as conn:
        conn.execute(
            "UPDATE muse_dispatch_log SET dispatched_at=?",
            ((t0 - timedelta(hours=3)).isoformat(timespec="seconds"),),
        )
    loop.tick(now=t0 + timedelta(minutes=1))
    assert len(alerts) == 1
    assert "chưa có file .mp4 thành phẩm" in alerts[0]

    # Repeated tick -> deduplicated (still 1 alert!)
    loop.tick(now=t0 + timedelta(minutes=10))
    assert len(alerts) == 1


def test_pick_theme_deduplicates_case_insensitively(tmp_path: Path):
    from social_manager.content_strategy import ContentStrategyScheduler

    strat = ContentStrategyScheduler(db_path=tmp_path / "theme.db")
    themes = ["Quiet discipline builds lasting freedom", "Fresh new theme"]
    with strat._immediate_tx() as conn:
        conn.execute(
            """INSERT INTO content_strategy_jobs(
                   job_key, profile, category, topic_label, day, slot, theme, prompt, status, created_at, updated_at
               ) VALUES('k1', 'Lieu Nhu Yen', 'life_philosophy', 'Life Philosophy', '2026-12-23', 'daily',
                        'Quiet Discipline Builds Lasting Freedom', 'p', 'completed', '2026-12-23', '2026-12-23')"""
        )
        picked = strat._pick_theme(conn, "Lieu Nhu Yen", "life_philosophy", themes, seed=0)
    assert picked == "Fresh new theme"
