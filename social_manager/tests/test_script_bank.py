# -*- coding: utf-8 -*-
"""Comprehensive unit tests for dual-category Weekly Script Bank (isolated SQLite only)."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from social_manager.script_bank import ScriptBank, init_script_bank_schema

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def test_script_bank_dedup_and_atomic_idempotent_reservation(tmp_path: Path) -> None:
    db = tmp_path / "sb.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)

    r1 = bank.add_script("life_philosophy", "Ep 1", "Quiet discipline builds lasting freedom.")
    r2 = bank.add_script("life_philosophy", "Ep 1 dup", "  quiet   discipline builds lasting freedom. ")
    assert r1["added"] is True
    assert r2["added"] is False
    assert r2["reason"] == "duplicate"
    assert bank.count_unused("life_philosophy") == 1

    res_a = bank.reserve_next("life_philosophy", "master:daily:2026-12-26")
    res_b = bank.reserve_next("life_philosophy", "master:daily:2026-12-26")
    assert res_a is not None and res_b is not None
    assert res_a["script_id"] == res_b["script_id"]
    assert res_a["status"] == "RESERVED"
    assert bank.count_unused("life_philosophy") == 0

    assert bank.reserve_next("life_philosophy", "master:daily:2026-12-27") is None
    assert bank.mark_consumed(res_a["script_id"], "master:daily:2026-12-26") is True
    assert bank.mark_consumed(res_a["script_id"], "master:daily:2026-12-26") is False

    # Published/consumed scripts cannot be re-added or reused
    r_dup_pub = bank.add_script("life_philosophy", "Ep 1 retry", "Quiet discipline builds lasting freedom.")
    assert r_dup_pub["added"] is False
    assert r_dup_pub["reason"] == "duplicate"


def test_dual_category_isolation_and_restart_persistence(tmp_path: Path) -> None:
    db = tmp_path / "sb.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)

    bank.add_script("fitness", "Squat", "Beginner bodyweight squat form check.")
    bank.add_script("life_philosophy", "Patience", "Patience outlasts hurried ambition.")

    # Fitness campaign gets only fitness script
    rf = bank.reserve_next("fitness", "master:daily:2026-12-25")
    assert rf is not None and rf["category"] == "fitness"

    # Cross-category lookup with same campaign_id fails closed
    with pytest.raises(ValueError):
        bank.reserve_next("life_philosophy", "master:daily:2026-12-25")

    # Life Philosophy campaign gets only life_philosophy script
    rl = bank.reserve_next("life_philosophy", "master:daily:2026-12-26")
    assert rl is not None and rl["category"] == "life_philosophy"

    # Simulated restart: fresh ScriptBank instance preserves reservations
    bank2 = ScriptBank(db)
    assert bank2.count_unused("fitness") == 0
    assert bank2.count_unused("life_philosophy") == 0
    rf2 = bank2.reserve_next("fitness", "master:daily:2026-12-25")
    assert rf2 is not None and rf2["script_id"] == rf["script_id"]


def test_concurrent_reservation_never_double_reserves(tmp_path: Path) -> None:
    db = tmp_path / "sb.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)
    bank.add_script("fitness", "Single", "Only one unique fitness script exists.")

    def _claim(cid: str):
        return ScriptBank(db).reserve_next("fitness", cid)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_claim, ["master:daily:2026-12-25", "master:daily:2026-12-27"]))

    non_none = [r for r in results if r is not None]
    assert len(non_none) == 1


def test_release_and_uncertain_block_blind_reuse(tmp_path: Path) -> None:
    db = tmp_path / "sb.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)
    bank.add_script("fitness", "Bridge", "Glute bridge activation slow pause.")

    r = bank.reserve_next("fitness", "master:daily:2026-12-25")
    assert r is not None
    # Pre-gen failure release works
    assert bank.release_reservation(r["script_id"], "master:daily:2026-12-25") is True
    assert bank.count_unused("fitness") == 1

    # Re-reserve and enter UNCERTAIN -> blind release blocked
    r2 = bank.reserve_next("fitness", "master:daily:2026-12-25")
    assert r2 is not None
    assert bank.mark_uncertain(r2["script_id"], "master:daily:2026-12-25") is True
    assert bank.release_reservation(r2["script_id"], "master:daily:2026-12-25") is False
    assert bank.count_unused("fitness") == 0

    # Explicit reconciliation unlocks UNCERTAIN -> CONSUMED
    assert bank.reconcile_uncertain(r2["script_id"], "master:daily:2026-12-25", "CONSUMED") is True
    assert bank.count_unused("fitness") == 0


def test_weekly_refill_both_categories_monday_0700_vn_idempotent(tmp_path: Path) -> None:
    db = tmp_path / "sb.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)

    mon_before = datetime(2026, 12, 28, 6, 59, tzinfo=VN_TZ)
    mon_exact = datetime(2026, 12, 28, 7, 0, tzinfo=VN_TZ)
    tue = datetime(2026, 12, 29, 8, 0, tzinfo=VN_TZ)
    assert bank.is_weekly_refill_window(mon_before) is False
    assert bank.is_weekly_refill_window(mon_exact) is True
    assert bank.is_weekly_refill_window(tue) is False

    res = bank.refill_all_categories(
        lambda cat, n: [{"title": f"{cat}-{i}", "script_text": f"Unique body {cat} #{i}"} for i in range(n)],
        target_min=7,
        now=mon_exact,
    )
    assert res["fitness"]["added"] == 7
    assert res["life_philosophy"]["added"] == 7
    assert bank.count_unused("fitness") == 7
    assert bank.count_unused("life_philosophy") == 7

    # Repeated tick does not over-generate
    res2 = bank.refill_all_categories(lambda cat, n: [], target_min=7, now=mon_exact)
    assert res2["fitness"]["needed"] == 0
    assert res2["life_philosophy"]["needed"] == 0
