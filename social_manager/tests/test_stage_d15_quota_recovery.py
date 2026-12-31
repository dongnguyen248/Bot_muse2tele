# -*- coding: utf-8 -*-
"""Stage D.15 tests — Muse Quota Recovery Monitor, notifications, continuation, and reactivation gates."""

from __future__ import annotations

import json
import threading
from pathlib import Path

import pytest

from social_manager.canary_guard import CanaryGuard
from social_manager.quota_recovery import (
    MuseQuotaRecoveryMonitor,
    atomic_set_video_automation,
    classify_quota_ui,
    compute_backoff_seconds,
    evaluate_reactivation_gates,
)


def test_quota_classification_rules():
    st, ev, _ = classify_quota_ui({
        "url": "https://muse.ai/",
        "logged_in": True,
        "banner_checked": True,
        "exhausted_banner": "You’ve reached your weekly video generation limit. Upgrade now to create more videos.",
    })
    assert st == "EXHAUSTED" and "weekly video generation limit" in ev

    # Banner disappeared WITHOUT positive evidence -> AVAILABLE_UNVERIFIED (never RECOVERY_CONFIRMED!)
    st2, _, _ = classify_quota_ui({
        "url": "https://muse.ai/",
        "logged_in": True,
        "banner_checked": True,
        "exhausted_banner": "",
        "positive_quota_evidence": "",
    })
    assert st2 == "AVAILABLE_UNVERIFIED"

    # Explicit positive evidence -> RECOVERY_CONFIRMED
    st3, ev3, _ = classify_quota_ui({
        "url": "https://muse.ai/",
        "logged_in": True,
        "banner_checked": True,
        "exhausted_banner": "",
        "positive_quota_evidence": "Video generations remaining: 5",
    })
    assert st3 == "RECOVERY_CONFIRMED" and "remaining: 5" in ev3

    # Session expired -> SESSION_ERROR
    st4, _, _ = classify_quota_ui({"url": "https://muse.ai/login", "logged_in": False})
    assert st4 == "SESSION_ERROR"

    # Parse/DOM error or malformed payload -> CHECK_ERROR
    st5, _, err5 = classify_quota_ui({"error": "dom_changed"})
    assert st5 == "CHECK_ERROR" and err5 == "dom_changed"
    st6, _, _ = classify_quota_ui(None)
    assert st6 == "CHECK_ERROR"


def test_notification_deduplication_backoff_and_restart_persistence(tmp_path: Path):
    db = tmp_path / "qr.db"
    sent = []
    mon = MuseQuotaRecoveryMonitor(db_path=db, notify_fn=lambda m: (sent.append(m), True)[1])

    snap_ex = lambda: {
        "url": "https://muse.ai/",
        "logged_in": True,
        "banner_checked": True,
        "exhausted_banner": "You’ve reached your weekly video generation limit.",
    }
    r1 = mon.check_once("Lieu Nhu Yen", snap_ex)
    assert r1["status"] == "EXHAUSTED" and r1["notified"] is True
    assert len(sent) == 1

    # Repeated identical status -> deduplicated (no second notification!)
    r2 = mon.check_once("Lieu Nhu Yen", snap_ex)
    assert r2["status"] == "EXHAUSTED" and r2["notified"] is False
    assert len(sent) == 1

    # Simulated restart with new monitor instance -> state preserved, still deduplicated
    mon2 = MuseQuotaRecoveryMonitor(db_path=db, notify_fn=lambda m: (sent.append(m), True)[1])
    r3 = mon2.check_once("Lieu Nhu Yen", snap_ex)
    assert r3["status"] == "EXHAUSTED" and r3["notified"] is False
    assert len(sent) == 1

    # Session error increases backoff and sends 1 new notification
    r4 = mon2.check_once("Lieu Nhu Yen", lambda: {"logged_in": False, "url": "https://muse.ai/login"})
    assert r4["status"] == "SESSION_ERROR" and r4["notified"] is True
    assert r4["consecutive_errors"] == 1
    assert r4["next_interval_seconds"] > 1800.0
    assert compute_backoff_seconds(5, 1800.0) == 4 * 3600.0


def test_concurrent_monitor_checks_are_prevented(tmp_path: Path):
    db = tmp_path / "conc.db"
    mon = MuseQuotaRecoveryMonitor(db_path=db)
    entered = threading.Event()
    release = threading.Event()

    def slow_snap():
        entered.set()
        release.wait(timeout=5)
        return {"url": "https://muse.ai/", "logged_in": True, "banner_checked": True}

    t = threading.Thread(target=lambda: mon.check_once("Lieu Nhu Yen", slow_snap))
    t.start()
    entered.wait(timeout=5)
    r_second = mon.check_once("Lieu Nhu Yen", lambda: {"url": "https://muse.ai/"})
    release.set()
    t.join()
    assert r_second["status"] == "skipped_concurrent"


def test_continuation_canary_guards_and_reactivation_gates(tmp_path: Path):
    db = tmp_path / "rec.db"
    cg = CanaryGuard(db)
    cg.arm("canary_d7_20261223_01", "Lieu Nhu Yen")
    cg.try_claim("canary_d7_20261223_01", "Lieu Nhu Yen:daily:2026-12-23")
    cg.mark_terminal("canary_d7_20261223_01", "failed", failure_reason="external_quota_exhausted")

    mon = MuseQuotaRecoveryMonitor(db_path=db)
    # Blocked when AVAILABLE_UNVERIFIED
    mon.check_once("Lieu Nhu Yen", lambda: {"url": "https://muse.ai/", "logged_in": True, "banner_checked": True})
    b1 = mon.prepare_continuation_canary(
        profile="Lieu Nhu Yen", new_canary_id="canary_cont_01",
        parent_canary_id="canary_d7_20261223_01", parent_job_key="Lieu Nhu Yen:daily:2026-12-23",
        parent_correlation_id="muse-24dc56cbae36", theme="Quiet Discipline Builds Lasting Freedom",
        missing_scenes=["writing in a notebook", "walking on a green tree-lined road"],
        owner="channel_manager", epoch=1, expected_epoch=1,
    )
    assert b1["allowed"] is False and "AVAILABLE_UNVERIFIED" in b1["reason"]

    # Confirm recovery
    mon.check_once("Lieu Nhu Yen", lambda: {
        "url": "https://muse.ai/", "logged_in": True, "banner_checked": True,
        "positive_quota_evidence": "Video generations remaining: 10",
    })
    # Blocked when uncertain dispatch present
    b2 = mon.prepare_continuation_canary(
        profile="Lieu Nhu Yen", new_canary_id="canary_cont_01",
        parent_canary_id="canary_d7_20261223_01", parent_job_key="Lieu Nhu Yen:daily:2026-12-23",
        parent_correlation_id="muse-24dc56cbae36", theme="Quiet Discipline Builds Lasting Freedom",
        missing_scenes=["writing in a notebook", "walking on a green tree-lined road"],
        owner="channel_manager", epoch=1, expected_epoch=1, has_uncertain_dispatch=True,
    )
    assert b2["allowed"] is False and b2["reason"] == "uncertain_dispatch_present"

    # Cannot reuse old canary ID
    b3 = mon.prepare_continuation_canary(
        profile="Lieu Nhu Yen", new_canary_id="canary_d7_20261223_01",
        parent_canary_id="canary_d7_20261223_01", parent_job_key="Lieu Nhu Yen:daily:2026-12-23",
        parent_correlation_id="muse-24dc56cbae36", theme="Quiet Discipline Builds Lasting Freedom",
        missing_scenes=["writing in a notebook", "walking on a green tree-lined road"],
        owner="channel_manager", epoch=1, expected_epoch=1,
    )
    assert b3["allowed"] is False and b3["reason"] == "cannot_reuse_parent_canary_id"

    # Valid continuation arms NEW canary while old canary stays failed
    ok = mon.prepare_continuation_canary(
        profile="Lieu Nhu Yen", new_canary_id="canary_cont_01",
        parent_canary_id="canary_d7_20261223_01", parent_job_key="Lieu Nhu Yen:daily:2026-12-23",
        parent_correlation_id="muse-24dc56cbae36", theme="Quiet Discipline Builds Lasting Freedom",
        missing_scenes=["writing in a notebook", "walking on a green tree-lined road"],
        owner="channel_manager", epoch=1, expected_epoch=1, target_duration_seconds=30,
    )
    assert ok["allowed"] is True
    assert ok["canary"]["canary_id"] == "canary_cont_01"
    assert cg.get("canary_d7_20261223_01")["state"] == "failed"
    assert "target ~30s" in ok["prompt"]

    # Reactivation gates: any single failure blocks reactivation
    g_fail, reasons = evaluate_reactivation_gates(
        quota_status="RECOVERY_CONFIRMED", continuation_canary_status="completed",
        qa_passed=True, all_required_platforms_published=True,
        has_uncertain_ops=True, owner="channel_manager", epoch=1, expected_epoch=1,
        safety_lock_active=False,
    )
    assert g_fail is False and "uncertain_ops_present" in reasons

    g_pass, reasons2 = evaluate_reactivation_gates(
        quota_status="RECOVERY_CONFIRMED", continuation_canary_status="completed",
        qa_passed=True, all_required_platforms_published=True,
        has_uncertain_ops=False, owner="channel_manager", epoch=1, expected_epoch=1,
        safety_lock_active=False,
    )
    assert g_pass is True and reasons2 == []

    # Atomic config write test on tmp file
    cfg_p = tmp_path / "channel_manager.json"
    cfg_p.write_text(json.dumps({"video_automation_enabled": False}), encoding="utf-8")
    updated = atomic_set_video_automation(cfg_p, True)
    assert updated["video_automation_enabled"] is True
    assert json.loads(cfg_p.read_text(encoding="utf-8"))["video_automation_enabled"] is True


def test_pick_rotating_available_profile_alternates_and_skips_exhausted(tmp_path: Path):
    from datetime import datetime, timezone

    db = tmp_path / "rot.db"
    mon = MuseQuotaRecoveryMonitor(db_path=db)
    profs = ["Lieu Nhu Yen", "dacdong.na"]

    # Day 0 (2026-12-23): prefers Lieu Nhu Yen; Day 1 (2026-12-24): prefers dacdong.na
    d0 = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)
    d1 = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
    assert mon.pick_rotating_available_profile(profs, anchor_date="2026-12-23", now=d0)["selected"] == "Lieu Nhu Yen"
    assert mon.pick_rotating_available_profile(profs, anchor_date="2026-12-23", now=d1)["selected"] == "dacdong.na"

    # Mark Lieu Nhu Yen EXHAUSTED -> Day 0 skips to dacdong.na
    mon.check_once("Lieu Nhu Yen", lambda: {
        "url": "https://muse.ai/",
        "logged_in": True,
        "banner_checked": True,
        "exhausted_banner": "You’ve reached your weekly video generation limit.",
    })
    mon.check_once("dacdong.na", lambda: {
        "url": "https://muse.ai/",
        "logged_in": True,
        "banner_checked": True,
        "exhausted_banner": "",
    })
    r0 = mon.pick_rotating_available_profile(profs, anchor_date="2026-12-23", now=d0)
    assert r0["preferred"] == "Lieu Nhu Yen"
    assert r0["selected"] == "dacdong.na"
    assert r0["reason"] == "AVAILABLE_UNVERIFIED"

    # Mark dacdong.na EXHAUSTED too -> returns None
    mon.check_once("dacdong.na", lambda: {
        "url": "https://muse.ai/",
        "logged_in": True,
        "banner_checked": True,
        "exhausted_banner": "You’ve reached your weekly video generation limit.",
    })
    r_none = mon.pick_rotating_available_profile(profs, anchor_date="2026-12-23", now=d0)
    assert r_none["selected"] is None
    assert r_none["reason"] == "all_profiles_unavailable"

    # allow_unverified=False skips AVAILABLE_UNVERIFIED when only unverified exists
    mon.check_once("dacdong.na", lambda: {"url": "https://muse.ai/", "logged_in": True, "banner_checked": True})
    assert mon.pick_rotating_available_profile(profs, now=d0, allow_unverified=False)["selected"] is None

    # Owner-confirmed 'AVAILABLE' status MUST be selected (even with allow_unverified=False)
    with mon._immediate_tx() as conn:
        conn.execute(
            "UPDATE muse_quota_monitor_state SET status='AVAILABLE', evidence='owner_confirmed_remaining_quota' WHERE profile='dacdong.na'"
        )
    r_avail = mon.pick_rotating_available_profile(profs, anchor_date="2026-12-23", now=d0, allow_unverified=False)
    assert r_avail["selected"] == "dacdong.na" and r_avail["reason"] == "AVAILABLE"
