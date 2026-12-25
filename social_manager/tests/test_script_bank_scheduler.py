# -*- coding: utf-8 -*-
"""Integration tests for WeeklyScriptBankScheduler (no Muse credits, mocked text generator)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from social_manager.script_bank import (
    ScriptBank,
    WeeklyScriptBankScheduler,
    format_weekly_report,
    init_script_bank_schema,
)

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def _mock_gen(cat: str, needed: int) -> list[dict[str, str]]:
    return [{"title": f"{cat} ep {i}", "script_text": f"Unique script for {cat} #{i}"} for i in range(needed)]


def test_monday_schedule_boundaries_and_no_duplicate_refill(tmp_path: Path) -> None:
    db = tmp_path / "sched.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)
    reports: list[str] = []
    sched = WeeklyScriptBankScheduler(bank, generator_fn=_mock_gen, notify_fn=reports.append, target_min=7)

    mon_0659 = datetime(2026, 12, 28, 6, 59, tzinfo=VN_TZ)
    mon_0700 = datetime(2026, 12, 28, 7, 0, tzinfo=VN_TZ)
    mon_0701 = datetime(2026, 12, 28, 7, 1, tzinfo=VN_TZ)

    # Monday 06:59 VN: not due
    assert sched.run_once(now=mon_0659)["status"] == "not_due"
    assert bank.count_unused("fitness") == 0
    assert bank.count_unused("life_philosophy") == 0

    # Monday 07:00 VN: due and fills BOTH categories to 7
    r1 = sched.run_once(now=mon_0700)
    assert r1["status"] == "COMPLETED"
    assert bank.count_unused("fitness") == 7
    assert bank.count_unused("life_philosophy") == 7
    assert len(reports) == 1
    assert "fitness: before=0, after=7, added=7" in reports[0]
    assert "life_philosophy: before=0, after=7, added=7" in reports[0]

    # Monday 07:01 VN: no duplicate refill for same ISO week
    r2 = sched.run_once(now=mon_0701)
    assert r2["status"] == "already_completed"
    assert len(reports) == 1


def test_downtime_catchup_and_stale_running_recovery(tmp_path: Path) -> None:
    db = tmp_path / "catchup.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)
    sched = WeeklyScriptBankScheduler(bank, generator_fn=_mock_gen, target_min=7)

    # Simulate crashed RUNNING claim from Monday 07:00 VN
    mon_0700 = datetime(2026, 12, 28, 7, 0, tzinfo=VN_TZ)
    claimed, _ = sched._claim_period(sched.period_key(mon_0700), mon_0700)
    assert claimed is True

    # Concurrent tick during RUNNING is blocked
    assert sched.run_once(now=mon_0700 + timedelta(minutes=2))["status"] == "already_running"

    # Tuesday 08:00 VN after downtime: stale recovery unlocks safe catch-up
    tue_0800 = datetime(2026, 12, 29, 8, 0, tzinfo=VN_TZ)
    assert sched.recover_stale_running(max_age_minutes=30, now=tue_0800) == 1
    r = sched.run_once(now=tue_0800)
    assert r["status"] == "COMPLETED"
    assert bank.count_unused("fitness") == 7
    assert bank.count_unused("life_philosophy") == 7


def test_concurrent_scheduler_ticks_claim_once(tmp_path: Path) -> None:
    db = tmp_path / "conc.db"
    init_script_bank_schema(db)
    mon_0700 = datetime(2026, 12, 28, 7, 0, tzinfo=VN_TZ)

    def _tick(_: int):
        b = ScriptBank(db)
        s = WeeklyScriptBankScheduler(b, generator_fn=_mock_gen, target_min=7)
        return s.run_once(now=mon_0700)["status"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(_tick, [1, 2]))

    assert statuses.count("COMPLETED") == 1
    assert any(st in ("already_running", "already_completed") for st in statuses)


def test_missing_provider_reported_honestly(tmp_path: Path) -> None:
    db = tmp_path / "noprov.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)
    reports: list[str] = []
    sched = WeeklyScriptBankScheduler(bank, generator_fn=None, notify_fn=reports.append, target_min=7)

    mon_0700 = datetime(2026, 12, 28, 7, 0, tzinfo=VN_TZ)
    res = sched.run_once(now=mon_0700)
    assert res["status"] == "MISSING_PROVIDER"
    assert len(reports) == 1
    assert "MISSING_PROVIDER" in reports[0]
    assert "Muse video credits NOT consumed" in reports[0]


def test_scheduler_start_stop_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "life.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)
    sched = WeeklyScriptBankScheduler(bank, generator_fn=None, poll_interval_seconds=10.0)
    assert sched.start() is True
    assert sched.is_running() is True
    assert sched.start() is False  # second start is a no-op
    sched.stop(timeout=3.0)
    assert sched.is_running() is False
