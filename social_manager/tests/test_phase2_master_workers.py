# -*- coding: utf-8 -*-
"""
Phase 2 automated tests — ONE MASTER BRAIN / FOUR MUSE WORKERS / ONE VIDEO PER DAY.
All Muse, browser, quota, and publishing calls are mocked. Zero real credits or posts.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from social_manager.master_strategy import (
    MasterDailyCoordinator,
    global_daily_job_key,
    load_master_strategy,
    validate_master_strategy,
    validate_publishing_route,
)
from social_manager.unified_orchestrator import UnifiedChannelManager

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
VALID_SHA = "a" * 64


def _sample_strategy(enabled: bool = True) -> dict:
    return {
        "strategy_id": "lieu-nhu-yen-master",
        "version": "1.0.0",
        "enabled": enabled,
        "timezone": "Asia/Ho_Chi_Minh",
        "daily_limit": 1,
        "target_duration_seconds": 30,
        "rotation_start_date": "2026-12-23",
        "rotation": ["life_philosophy", "fitness"],
        "platforms": ["fanpage", "tiktok", "youtube"],
        "canonical_character": {
            "character_id": "lieu_nhu_yen_v1",
            "display_name": "Lieu Nhu Yen",
            "appearance": "Locked consistent reference identity",
            "voice_style": "Calm warm clear voice",
            "tone": "Supportive authentic",
            "prompt_template": "[{category}] {character_name} ({character_id}) | {topic} | {target_duration}s",
        },
        "categories": {
            "life_philosophy": {"enabled": enabled, "seed_themes": ["Quiet discipline", "Outgrowing comparison"]},
            "fitness": {"enabled": enabled, "seed_themes": ["30s wall push-ups", "Glute bridge form"]},
        },
    }


def _setup_four_workers(coord: MasterDailyCoordinator, *, all_available: bool = True) -> None:
    coord.register_workers([
        {"worker_id": "worker-1", "profile": "Lieu Nhu Yen", "enabled": True},
        {"worker_id": "worker-2", "profile": "dacdong.na", "enabled": True},
        {"worker_id": "worker-3", "profile": "dacdong.hcm", "enabled": True},
        {"worker_id": "worker-4", "profile": "dtaolaixe", "enabled": True},
    ])
    if all_available:
        for wid in ("worker-1", "worker-2", "worker-3", "worker-4"):
            coord.update_worker_health(wid, browser_status="ONLINE", quota_status="CONFIRMED_AVAILABLE")


# ---------- CONFIGURATION ----------


def test_missing_and_invalid_strategy_config_blocked(tmp_path: Path) -> None:
    missing = load_master_strategy(tmp_path / "missing.json")
    assert missing["status"] == "missing"
    assert missing["valid"] is False
    assert missing["enabled"] is False

    bad_path = tmp_path / "bad.json"
    bad_path.write_text("{not-json", encoding="utf-8")
    bad = load_master_strategy(bad_path)
    assert bad["status"] == "invalid"
    assert bad["valid"] is False

    secret_cfg = _sample_strategy(enabled=True)
    secret_cfg["api_key"] = "should-fail"
    res = validate_master_strategy(secret_cfg)
    assert res["status"] == "invalid"
    assert any("forbidden_secret_fields" in e for e in res["errors"])

    limit_cfg = _sample_strategy(enabled=True)
    limit_cfg["daily_limit"] = 4
    res2 = validate_master_strategy(limit_cfg)
    assert res2["status"] == "invalid"
    assert "daily_limit_must_equal_1" in res2["errors"]


def test_unified_channel_manager_loads_strategy_config_path(tmp_path: Path) -> None:
    cfg_path = tmp_path / "content_strategy.json"
    cfg_path.write_text(json.dumps(_sample_strategy(enabled=True)), encoding="utf-8")
    mgr = UnifiedChannelManager(
        db_path=tmp_path / "mgr.db",
        social_data_dir=tmp_path,
        strategy_config_path=cfg_path,
    )
    assert mgr.strategy_config_result["status"] == "valid_enabled"
    assert mgr.strategy.get_config()["enabled"] is True

    # Missing config stays explicitly disabled/missing
    mgr2 = UnifiedChannelManager(
        db_path=tmp_path / "mgr2.db",
        social_data_dir=tmp_path,
        strategy_config_path=tmp_path / "nope.json",
    )
    assert mgr2.strategy_config_result["status"] == "missing"
    assert mgr2.strategy.get_config()["enabled"] is False


# ---------- GLOBAL DAILY LIMIT & TIMEZONE ----------


def test_global_daily_limit_and_concurrent_ticks(tmp_path: Path) -> None:
    coord = MasterDailyCoordinator(db_path=tmp_path / "db.sqlite", auto_migrate=True)
    _setup_four_workers(coord, all_available=True)
    sr = validate_master_strategy(_sample_strategy(enabled=True))
    now = datetime(2026, 12, 25, 8, 0, 0, tzinfo=VN_TZ)

    results = []
    threads = [
        threading.Thread(target=lambda: results.append(coord.plan_and_reserve_daily_campaign(sr, now=now)))
        for _ in range(4)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    statuses = [r["status"] for r in results]
    assert statuses.count("RESERVED") == 1
    assert statuses.count("EXISTING") == 3
    camp = coord.get_campaign("2026-12-25")
    assert camp is not None
    assert camp["campaign_id"] == global_daily_job_key("2026-12-25")


def test_timezone_boundary_uses_asia_ho_chi_minh(tmp_path: Path) -> None:
    coord = MasterDailyCoordinator(db_path=tmp_path / "tz.sqlite", auto_migrate=True)
    _setup_four_workers(coord, all_available=True)
    sr = validate_master_strategy(_sample_strategy(enabled=True))
    # 2026-12-24 17:00 UTC == 2026-12-25 00:00 Asia/Ho_Chi_Minh
    utc_dt = datetime(2026, 12, 24, 17, 0, 0, tzinfo=ZoneInfo("UTC"))
    res = coord.plan_and_reserve_daily_campaign(sr, now=utc_dt)
    assert res["status"] == "RESERVED"
    assert res["campaign"]["business_date"] == "2026-12-25"
    assert res["campaign"]["campaign_id"] == "master:daily:2026-12-25"


# ---------- ROUND ROBIN & WORKER ELIGIBILITY ----------


def test_round_robin_rotates_and_persists_across_restart(tmp_path: Path) -> None:
    db = tmp_path / "rr.sqlite"
    sr = validate_master_strategy(_sample_strategy(enabled=True))
    picked = []
    for d in (25, 26, 27, 28, 29):
        coord = MasterDailyCoordinator(db_path=db, auto_migrate=True)  # simulate fresh process restart
        if d == 25:
            _setup_four_workers(coord, all_available=True)
        now = datetime(2026, 12, d, 8, 0, 0, tzinfo=VN_TZ)
        res = coord.plan_and_reserve_daily_campaign(sr, now=now)
        assert res["status"] == "RESERVED"
        wid = res["campaign"]["selected_worker_id"]
        picked.append(wid)
        coord.release_worker_lease(wid, res["campaign"]["campaign_id"], succeeded=True, now=now)

    assert picked == ["worker-1", "worker-2", "worker-3", "worker-4", "worker-1"]


def test_ineligible_workers_skipped_and_unknown_never_selected(tmp_path: Path) -> None:
    coord = MasterDailyCoordinator(db_path=tmp_path / "skip.sqlite", auto_migrate=True)
    coord.register_workers([
        {"worker_id": "worker-1", "profile": "Lieu Nhu Yen", "enabled": False},
        {"worker_id": "worker-2", "profile": "dacdong.na", "enabled": True},
        {"worker_id": "worker-3", "profile": "dacdong.hcm", "enabled": True},
        {"worker_id": "worker-4", "profile": "dtaolaixe", "enabled": True},
    ])
    coord.update_worker_health("worker-2", browser_status="OFFLINE", quota_status="CONFIRMED_AVAILABLE")
    coord.update_worker_health("worker-3", browser_status="ONLINE", quota_status="EXHAUSTED")
    coord.update_worker_health("worker-4", browser_status="ONLINE", quota_status="UNKNOWN")

    sr = validate_master_strategy(_sample_strategy(enabled=True))
    res = coord.plan_and_reserve_daily_campaign(sr, now=datetime(2026, 12, 25, 8, 0, 0, tzinfo=VN_TZ))
    assert res["status"] == "BLOCKED"
    assert res["reason"] == "no_eligible_worker"
    reasons = {s["worker_id"]: s["reason"] for s in res["skipped"]}
    assert reasons == {
        "worker-1": "DISABLED",
        "worker-2": "OFFLINE",
        "worker-3": "EXHAUSTED",
        "worker-4": "UNKNOWN",
    }
    assert coord.get_campaign("2026-12-25")["state"] == "BLOCKED"


# ---------- CANONICAL CHARACTER, GENERATION, QA, ROUTE GUARD, PUBLISHING ----------


def test_canonical_character_preserved_and_single_asset_multi_platform_publish(tmp_path: Path) -> None:
    coord = MasterDailyCoordinator(db_path=tmp_path / "e2e.sqlite", auto_migrate=True)
    _setup_four_workers(coord, all_available=False)
    # Only worker-3 is AVAILABLE
    coord.update_worker_health("worker-3", browser_status="ONLINE", quota_status="CONFIRMED_AVAILABLE")

    sr = validate_master_strategy(_sample_strategy(enabled=True))
    now = datetime(2026, 12, 26, 8, 0, 0, tzinfo=VN_TZ)  # fitness day
    plan = coord.plan_and_reserve_daily_campaign(sr, now=now)
    assert plan["status"] == "RESERVED"
    assert plan["campaign"]["selected_worker_id"] == "worker-3"
    assert "Lieu Nhu Yen (lieu_nhu_yen_v1)" in plan["campaign"]["prompt"]

    vid = tmp_path / "video.mp4"
    vid.write_bytes(b"fake-video-bytes")
    gen_calls = []
    pub_calls = []

    def fake_dispatch(c):
        gen_calls.append(c["selected_worker_id"])
        return {"status": "completed", "video_path": str(vid), "media_sha256": VALID_SHA}

    def fake_publish(p):
        pub_calls.append((p["platform"], p["destination"], p["media_sha256"]))
        return {"status": "published", "url": f"https://example.com/{p['platform']}"}

    out = coord.execute_campaign(
        "2026-12-26",
        dispatch_fn=fake_dispatch,
        qa_fn=lambda _: (True, "qa_ok"),
        destinations={"fanpage": ["1449298061607830"], "tiktok": ["dong.nguyen648"]},
        channel_topics={"fanpage:1449298061607830": ["daily-home-fit"], "tiktok:dong.nguyen648": ["daily-home-fit"]},
        publish_fn=fake_publish,
        now=now,
    )
    assert out["status"] == "PUBLISHED"
    assert len(gen_calls) == 1
    assert len(pub_calls) == 2
    assert all(sha == VALID_SHA for _, _, sha in pub_calls)


def test_a1_route_mismatch_and_qa_failure_block_publishing(tmp_path: Path) -> None:
    ok, reason = validate_publishing_route(
        "life_philosophy",
        {"fanpage": ["1449298061607830"]},
        {"fanpage:1449298061607830": ["daily-home-fit"]},
    )
    assert ok is False
    assert "topic_route_mismatch" in reason

    coord = MasterDailyCoordinator(db_path=tmp_path / "qa.sqlite", auto_migrate=True)
    _setup_four_workers(coord, all_available=True)
    sr = validate_master_strategy(_sample_strategy(enabled=True))
    now = datetime(2026, 12, 25, 8, 0, 0, tzinfo=VN_TZ)  # life_philosophy day
    coord.plan_and_reserve_daily_campaign(sr, now=now)
    vid = tmp_path / "bad.mp4"
    vid.write_bytes(b"bad")
    pub_called = []

    out = coord.execute_campaign(
        "2026-12-25",
        dispatch_fn=lambda _: {"status": "completed", "video_path": str(vid), "media_sha256": VALID_SHA},
        qa_fn=lambda _: (False, "ffprobe_missing"),
        destinations={"fanpage": ["1449298061607830"]},
        channel_topics={"fanpage:1449298061607830": ["life-philosophy"]},
        publish_fn=lambda p: pub_called.append(p) or {"status": "published"},
        now=now,
    )
    assert out["status"] == "QA_REJECTED"
    assert pub_called == []


def test_uncertain_generation_and_crash_recovery_never_blind_retry(tmp_path: Path) -> None:
    coord = MasterDailyCoordinator(db_path=tmp_path / "rec.sqlite", auto_migrate=True)
    _setup_four_workers(coord, all_available=True)
    sr = validate_master_strategy(_sample_strategy(enabled=True))
    now = datetime(2026, 12, 25, 8, 0, 0, tzinfo=VN_TZ)
    coord.plan_and_reserve_daily_campaign(sr, now=now)
    calls = []

    def boom_dispatch(_):
        calls.append(1)
        raise TimeoutError("muse timeout")

    out1 = coord.execute_campaign("2026-12-25", dispatch_fn=boom_dispatch, now=now)
    assert out1["status"] == "UNCERTAIN"
    # Second execute attempt must NOT call dispatch again
    out2 = coord.execute_campaign("2026-12-25", dispatch_fn=boom_dispatch, now=now)
    assert out2["status"] == "UNCERTAIN"
    assert len(calls) == 1

    # Simulate crash while stuck in PUBLISHING
    coord._set_campaign("master:daily:2026-12-25", state="PUBLISHING", now=now)
    pub_calls = []
    out3 = coord.execute_campaign("2026-12-25", publish_fn=lambda _: pub_calls.append(1) or {"status": "published"}, now=now)
    assert out3["status"] == "UNCERTAIN"
    assert pub_calls == []


def test_readiness_snapshot_honest_reporting(tmp_path: Path) -> None:
    coord = MasterDailyCoordinator(db_path=tmp_path / "snap.sqlite", auto_migrate=True)
    _setup_four_workers(coord, all_available=False)
    coord.update_worker_health("worker-1", browser_status="ONLINE", quota_status="EXHAUSTED")
    snap = coord.readiness_snapshot(load_master_strategy(tmp_path / "missing.json"))
    assert snap["strategy_status"] == "missing"
    assert snap["strategy_enabled"] is False
    assert snap["workers_total"] == 4
    assert snap["workers_eligible"] == []
