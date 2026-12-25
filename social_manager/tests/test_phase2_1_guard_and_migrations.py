# -*- coding: utf-8 -*-
"""
Phase 2.1 — Universal Publishing Policy Guard & Explicit Migrations tests.
All external adapters mocked. Zero real Muse credits or publishing.
"""

from __future__ import annotations

import os
import shutil
import sqlite3
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from social_manager.master_strategy import (
    PHASE2_SCHEMA_VERSION,
    MasterDailyCoordinator,
    apply_phase2_migrations,
    check_phase2_schema,
)
from social_manager.publishing_guard import PublishingPolicyGuard, load_channel_topics
from social_manager.publishing_manager import PublishingManager

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
PHASE0_BACKUP_DB = Path(
    os.environ.get(
        "PHASE0_BACKUP_DIR",
        r"C:\Users\dacdo\.gemini\antigravity\brain\ea826ea5-2e89-4cc5-a8bf-20b735300415\scratch\phase0_backup",
    )
) / "social_manager.db"

FIT_TOPICS = {
    "fanpage:1449298061607830": ["daily-home-fit"],
    "tiktok:dong.nguyen648": ["daily-home-fit"],
    "youtube:Fitnesstrainer-u9o": ["daily-home-fit"],
}
FIT_DEST = {
    "fanpage": ["1449298061607830"],
    "tiktok": ["dong.nguyen648"],
    "youtube": ["Fitnesstrainer-u9o"],
}


def test_guard_blocks_life_philosophy_to_daily_home_fit() -> None:
    v = PublishingPolicyGuard.validate("life-philosophy", None, FIT_DEST, FIT_TOPICS)
    assert v["allowed"] is False
    assert v["status"] == "BLOCKED"
    assert v["reason_code"] == "topic_route_mismatch"


def test_guard_allows_compatible_fitness_route() -> None:
    v = PublishingPolicyGuard.validate("fitness", None, FIT_DEST, FIT_TOPICS)
    assert v["allowed"] is True
    assert v["status"] == "ALLOWED"
    assert v["reason_code"] == "routes_compatible"


def test_guard_blocks_missing_topic_and_never_infers_from_profile() -> None:
    v = PublishingPolicyGuard.validate("", {"profile": "Lieu Nhu Yen"}, FIT_DEST, FIT_TOPICS)
    assert v["allowed"] is False
    assert v["reason_code"] == "missing_topic"


def test_guard_blocks_missing_destination_and_unknown_mapping() -> None:
    v1 = PublishingPolicyGuard.validate("fitness", None, {}, FIT_TOPICS)
    assert v1["allowed"] is False
    assert v1["reason_code"] == "missing_destination"

    v2 = PublishingPolicyGuard.validate("fitness", None, {"fanpage": ["999999"]}, FIT_TOPICS)
    assert v2["allowed"] is False
    assert v2["reason_code"] == "unknown_channel_mapping"


def test_guard_fails_closed_when_policy_unavailable() -> None:
    v = PublishingPolicyGuard.validate("fitness", None, FIT_DEST, None)
    assert v["allowed"] is False
    assert v["reason_code"] == "policy_unavailable"


def test_guard_blocks_unknown_category() -> None:
    v = PublishingPolicyGuard.validate("crypto-signals", None, FIT_DEST, FIT_TOPICS)
    assert v["allowed"] is False
    assert v["reason_code"] == "topic_route_mismatch"


def test_publishing_manager_blocks_mismatch_before_executor(tmp_path: Path) -> None:
    pm = PublishingManager(db_path=tmp_path / "pm.db")
    called = []
    res = pm.publish_content(
        "c_life_1",
        ["fanpage", "tiktok"],
        lambda job: called.append(job) or {"status": "published"},
        profile="dacdong.na",
        content_category="life-philosophy",
        destinations=FIT_DEST,
        channel_topics=FIT_TOPICS,
        enforce_route_guard=True,
    )
    assert called == []
    assert all(r["status"] == "blocked" for r in res.values())
    assert all(r["reason_code"] == "topic_route_mismatch" for r in res.values())


def test_auto_review_check_route_policy_blocks_a1_mismatch() -> None:
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "muse_telebot"))
    import auto_review

    v = auto_review.check_route_policy("life-philosophy", FIT_DEST, FIT_TOPICS)
    assert v["allowed"] is False
    assert v["reason_code"] == "topic_route_mismatch"

    v_ok = auto_review.check_route_policy("daily-home-fit", FIT_DEST, FIT_TOPICS)
    assert v_ok["allowed"] is True


def test_load_channel_topics_missing_file_fails_closed(tmp_path: Path) -> None:
    ch, err = load_channel_topics(tmp_path / "missing_post_map.json")
    assert ch == {}
    assert "policy_file_not_found" in err


def test_explicit_migration_on_isolated_phase0_backup(tmp_path: Path) -> None:
    if not PHASE0_BACKUP_DB.is_file():
        pytest.skip("Phase 0 backup DB not present")
    db = tmp_path / "phase0_mig.db"
    shutil.copy2(PHASE0_BACKUP_DB, db)

    # 1. Before migration: strictly read-only check reports MIGRATION_REQUIRED
    before = check_phase2_schema(db)
    assert before["ready"] is False
    assert before["status"] == "MIGRATION_REQUIRED"
    assert len(before["missing_tables"]) == 3

    # 2. Normal MasterDailyCoordinator init does NOT implicitly create tables!
    coord = MasterDailyCoordinator(db_path=db)
    still_missing = coord.schema_status()
    assert still_missing["ready"] is False
    assert still_missing["status"] == "MIGRATION_REQUIRED"

    # Attempting to plan returns MIGRATION_REQUIRED without modifying DB
    plan = coord.plan_and_reserve_daily_campaign({"valid": True, "enabled": True, "config": {}})
    assert plan["status"] == "MIGRATION_REQUIRED"

    # 3. Explicit migration creates tables atomically (28 -> 32 incl. schema_migrations)
    con0 = sqlite3.connect(str(db))
    t0 = con0.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    p0 = con0.execute("SELECT COUNT(*) FROM publishing_jobs").fetchone()[0]
    con0.close()

    mig1 = apply_phase2_migrations(db)
    assert mig1["ready"] is True
    assert mig1["status"] == "READY"
    assert mig1["schema_version"] == PHASE2_SCHEMA_VERSION
    assert mig1["integrity_check"] == "ok"

    # 4. Idempotent repeat migration
    mig2 = apply_phase2_migrations(db)
    assert mig2["ready"] is True
    assert mig2["integrity_check"] == "ok"

    con1 = sqlite3.connect(str(db))
    t1 = con1.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table'").fetchone()[0]
    p1 = con1.execute("SELECT COUNT(*) FROM publishing_jobs").fetchone()[0]
    con1.close()
    assert t0 == 28
    assert t1 == 32  # 28 existing + 3 Phase 2 + schema_migrations
    assert p0 == p1 == 13
