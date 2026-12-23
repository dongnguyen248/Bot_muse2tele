# -*- coding: utf-8 -*-
"""Stage D migration & production orchestration tests."""

from __future__ import annotations

import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

from social_manager.unified_orchestrator import (
    StageDOrchestratorLoop,
    UnifiedChannelManager,
    validate_video_qa,
)

SOCIAL_POST_DIR = Path(__file__).resolve().parent.parent.parent / "social_post"
if str(SOCIAL_POST_DIR) not in sys.path:
    sys.path.insert(0, str(SOCIAL_POST_DIR))
import auto_post  # noqa: E402


def test_stage_d_video_qa_gates(tmp_path: Path):
    ok, why = validate_video_qa(tmp_path / "missing.mp4")
    assert ok is False and "not_found" in why

    bad_ext = tmp_path / "clip.txt"
    bad_ext.write_bytes(b"x" * 2048)
    ok, why = validate_video_qa(bad_ext)
    assert ok is False and "unsupported_ext" in why

    tiny = tmp_path / "tiny.mp4"
    tiny.write_bytes(b"x" * 10)
    ok, why = validate_video_qa(tiny)
    assert ok is False and "too_small" in why

    good = tmp_path / "good.mp4"
    good.write_bytes(b"\x00\x00\x00\x00ftyp" + b"a" * 2048)
    ok, why = validate_video_qa(
        good,
        probe_fn=lambda _p: {"duration": 30.0, "has_video": True, "has_audio": True},
    )
    assert ok is True and "qa_ok" in why


def test_stage_d_loop_ownership_flags_and_resilience(tmp_path: Path):
    db = tmp_path / "sd.db"
    cfg = {
        "enabled": True,
        "rotation_start_date": "2026-12-23",
        "rotation": ["life_philosophy", "fitness"],
        "daily_window_hours": [0, 24],
        "categories": {
            "life_philosophy": {"enabled": True, "topic_label": "Life Philosophy", "seed_themes": ["Theme A"]},
        },
    }
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path, strategy_config=cfg)
    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True, "analytics_enabled": True},
        interval_seconds=10.0,
    )
    # Blocked while owner is legacy
    assert loop.tick(now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))["status"] == "blocked_not_owner"

    # Switch to channel_manager -> runs daily cycle & ingests analytics safely
    um.set_owner("channel_manager", actor="owner")
    res = loop.tick(now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))
    assert res["ran"] is True and res["cycle"]["job"]["category"] == "life_philosophy"
    assert res["analytics"]["files"] == 0

    # Loop survives transient exception and shuts down cleanly
    hits = []
    ev = threading.Event()

    def flaky_tick():
        hits.append(1)
        if len(hits) == 1:
            raise RuntimeError("transient")
        ev.set()
        return {"status": "ok"}

    loop.tick = flaky_tick  # type: ignore[method-assign]
    orig_wait = loop._stop_event.wait
    loop._stop_event.wait = lambda _t: orig_wait(0.02)  # type: ignore[method-assign]
    assert loop.start() is True
    assert loop.start() is False
    assert ev.wait(timeout=3.0)
    loop.stop(timeout=2.0)
    assert loop.is_running is False


def test_stage_d_rollback_to_legacy_and_retransfer(tmp_path: Path):
    db = tmp_path / "rb.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path)
    assert um.get_owner() == "legacy" and um.get_epoch() == 0

    um.set_owner("channel_manager", actor="owner")
    assert um.get_owner() == "channel_manager" and um.get_epoch() == 1
    assert auto_post._acquire_legacy_upload_lease("test", db_path=db) == ""

    rb = um.rollback_to_legacy(actor="owner")
    assert rb == {"owner": "legacy", "epoch": 2}
    lid = auto_post._acquire_legacy_upload_lease("test", db_path=db)
    assert lid and lid != "no_db_legacy"
    auto_post._release_legacy_upload_lease(lid, db_path=db)


def test_stage_d_partial_publishing_and_reconciliation(tmp_path: Path):
    db = tmp_path / "pub.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path)

    def exec_fn(job):
        if job["platform"] == "fanpage":
            return {"ok": True, "url": "https://fb.com/1"}
        if job["platform"] == "tiktok":
            return {"ok": False, "status": "failed", "error": "exit_3"}
        raise RuntimeError("timeout")

    res = um.publisher.publish_content("cnt:sd1", ["fanpage", "tiktok", "youtube"], exec_fn, profile="Lieu Nhu Yen", video_path="/v/1.mp4")
    assert res["fanpage"]["status"] == "published"
    assert res["tiktok"]["status"] == "failed"
    assert res["youtube"]["status"] == "uncertain"

    # Retry blocked for uncertain, allowed for failed
    assert um.publisher.retry_failed_job("pub:cnt:sd1:youtube") is None
    assert um.publisher.retry_failed_job("pub:cnt:sd1:tiktok")["status"] == "pending"

    # Reconcile uncertain -> published with evidence
    um.publisher.reconcile_job("pub:cnt:sd1:youtube", "published", resolved_by="owner", evidence_note="verified", published_url="https://youtu.be/abc")
    assert um.publisher.get_job("pub:cnt:sd1:youtube")["status"] == "published"
