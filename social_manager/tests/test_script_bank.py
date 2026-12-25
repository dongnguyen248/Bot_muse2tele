# -*- coding: utf-8 -*-
"""Unit tests for Weekly Script Bank integration (isolated SQLite only)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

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

    # Idempotent reservation for same campaign_id
    res_a = bank.reserve_next("life_philosophy", "master:daily:2026-12-26")
    res_b = bank.reserve_next("life_philosophy", "master:daily:2026-12-26")
    assert res_a is not None and res_b is not None
    assert res_a["script_id"] == res_b["script_id"]
    assert res_a["status"] == "RESERVED"
    assert bank.count_unused("life_philosophy") == 0

    # Another campaign cannot consume the reserved script
    assert bank.reserve_next("life_philosophy", "master:daily:2026-12-27") is None

    # Consume works once
    assert bank.mark_consumed(res_a["script_id"], "master:daily:2026-12-26") is True
    assert bank.mark_consumed(res_a["script_id"], "master:daily:2026-12-26") is False


def test_script_bank_release_on_pre_gen_failure(tmp_path: Path) -> None:
    db = tmp_path / "sb.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)
    bank.add_script("fitness", "Squat", "30-second beginner bodyweight squat form check.")

    r = bank.reserve_next("fitness", "master:daily:2026-12-25")
    assert r is not None
    assert bank.count_unused("fitness") == 0
    assert bank.release_reservation(r["script_id"], "master:daily:2026-12-25") is True
    assert bank.count_unused("fitness") == 1


def test_weekly_refill_window_monday_0700_vn_and_target_seven(tmp_path: Path) -> None:
    db = tmp_path / "sb.db"
    init_script_bank_schema(db)
    bank = ScriptBank(db)

    mon_before = datetime(2026, 12, 28, 6, 59, tzinfo=VN_TZ)
    mon_exact = datetime(2026, 12, 28, 7, 0, tzinfo=VN_TZ)
    tue = datetime(2026, 12, 29, 8, 0, tzinfo=VN_TZ)
    assert bank.is_weekly_refill_window(mon_before) is False
    assert bank.is_weekly_refill_window(mon_exact) is True
    assert bank.is_weekly_refill_window(tue) is False

    out = bank.refill_if_needed(
        "life_philosophy",
        lambda cat, n: [{"title": f"Ep {i}", "script_text": f"Unique script body #{i} for {cat}"} for i in range(n)],
        target_min=7,
        now=mon_exact,
    )
    assert out["needed"] == 7
    assert out["added"] == 7
    assert out["unused_after"] == 7

    # Second run does not over-generate
    out2 = bank.refill_if_needed("life_philosophy", lambda cat, n: [], target_min=7, now=mon_exact)
    assert out2["needed"] == 0
    assert out2["added"] == 0
