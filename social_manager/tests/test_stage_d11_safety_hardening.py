# -*- coding: utf-8 -*-
"""Stage D.11 regression tests — mandatory fail-closed QA, auth/epoch/canary revalidation, LOW fixes."""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path

import pytest

from social_manager.canary_guard import CanaryGuard
from social_manager.content_strategy import ContentStrategyScheduler
from social_manager.muse_dispatch import MuseDispatchAdapter
from social_manager.unified_orchestrator import StageDOrchestratorLoop, UnifiedChannelManager
from social_manager.video_qa import probe_video_metadata, validate_video_qa


def _strategy_cfg():
    return {
        "enabled": True,
        "max_concurrent_jobs": 1,
        "stale_running_seconds": 3600,
        "max_attempts": 1,
        "retry_backoff_seconds": 0,
        "max_qa_attempts": 1,
        "rotation_start_date": "2026-12-23",
        "rotation": ["life_philosophy", "fitness"],
        "daily_window_hours": [0, 24],
        "platforms": ["fanpage", "tiktok", "youtube"],
        "categories": {
            "life_philosophy": {"enabled": True, "topic_label": "Life Philosophy", "seed_themes": ["Theme"]},
            "fitness": {"enabled": True, "topic_label": "Daily Home Fit", "seed_themes": ["Theme"]},
        },
    }


def _setup_submitted(tmp_path: Path):
    db = tmp_path / "d11.db"
    cg = CanaryGuard(db)
    cg.arm("c_d11", "Lieu Nhu Yen")
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path, strategy_config=_strategy_cfg())
    um.set_owner("channel_manager", actor="owner")
    adapter = MuseDispatchAdapter(db_path=db, chat_lookup_fn=lambda p: {"key": p}, muse_send_fn=lambda *_a, **_k: (True, "ok"))
    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True},
        dispatch_fn=adapter,
        canary_guard=cg,
        canary_id="c_d11",
    )
    res = loop.tick(now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))
    return db, cg, um, adapter, loop, res["cycle"]["job"]


def test_complete_generation_never_bypasses_qa(tmp_path: Path):
    db = tmp_path / "md.db"
    a = MuseDispatchAdapter(db_path=db, chat_lookup_fn=lambda p: {"key": p}, muse_send_fn=lambda *_a, **_k: (True, "ok"))
    vid = tmp_path / "corrupt.mp4"
    vid.write_bytes(b"not-a-video" * 500)

    # qa_fn omitted -> uses strict validate_video_qa -> FAIL on corrupt file
    a({"job_key": "k1", "profile": "P", "prompt": "go"})
    r1 = a.complete_generation("k1", str(vid))
    assert r1["status"] == "failed" and r1["qa_status"] == "failed"

    # qa_fn=None -> still strict validate_video_qa -> FAIL
    a({"job_key": "k2", "profile": "P", "prompt": "go"})
    r2 = a.complete_generation("k2", str(vid), qa_fn=None)
    assert r2["status"] == "failed" and r2["qa_status"] == "failed"

    # Unexpected QA exception -> fail-closed
    a({"job_key": "k3", "profile": "P", "prompt": "go"})
    r3 = a.complete_generation("k3", str(vid), qa_fn=lambda _p: (_ for _ in ()).throw(RuntimeError("boom")))
    assert r3["status"] == "failed" and "qa_exception" in r3["qa_notes"]

    # Missing media path -> FAIL
    a({"job_key": "k4", "profile": "P", "prompt": "go"})
    r4 = a.complete_generation("k4", str(tmp_path / "missing.mp4"))
    assert r4["status"] == "failed"

    # QA passes -> completed
    a({"job_key": "k5", "profile": "P", "prompt": "go"})
    r5 = a.complete_generation("k5", str(vid), qa_fn=lambda _p: (True, "ok"))
    assert r5["status"] == "completed" and r5["qa_status"] == "passed"


def test_record_generation_result_never_bypasses_qa(tmp_path: Path):
    sched = ContentStrategyScheduler(db_path=tmp_path / "cs.db", config=_strategy_cfg())
    bad = tmp_path / "bad.mp4"
    bad.write_bytes(b"garbage" * 400)

    j1 = sched.enqueue_rotating_daily_job("P", now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))
    r1 = sched.record_generation_result(j1["id"], video_path=str(bad))
    assert r1["status"] == "failed" and r1["qa_status"] == "failed"

    j2 = sched.enqueue_rotating_daily_job("P", now=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc))
    r2 = sched.record_generation_result(j2["id"], video_path=str(bad), qa_fn=None)
    assert r2["status"] == "failed" and r2["qa_status"] == "failed"

    j3 = sched.enqueue_rotating_daily_job("P", now=datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc))
    r3 = sched.record_generation_result(
        j3["id"], video_path=str(bad), qa_fn=lambda _p: (_ for _ in ()).throw(ValueError("bad"))
    )
    assert r3["status"] == "failed" and "qa_exception" in r3["qa_notes"]

    j4 = sched.enqueue_rotating_daily_job("P", now=datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc))
    r4 = sched.record_generation_result(j4["id"], video_path=str(bad), qa_fn=lambda _p: (True, "ok"))
    assert r4["status"] == "completed" and r4["qa_status"] == "passed"


def test_complete_and_publish_enforces_owner_epoch_and_canary(tmp_path: Path):
    _db, cg, um, adapter, loop, job = _setup_submitted(tmp_path)
    vid = tmp_path / "valid.mp4"
    vid.write_bytes(b"0" * 4096)

    # Wrong owner -> blocked
    um.set_owner("legacy", actor="owner")
    out_owner = loop.complete_and_publish(job["id"], str(vid), qa_fn=lambda _p: (True, "ok"))
    assert out_owner["status"] == "blocked_not_owner"
    assert um.publisher.list_jobs() == []

    # Restore owner (epoch incremented to 3), set stale expected_epoch -> blocked
    um.set_owner("channel_manager", actor="owner")
    loop.expected_epoch = 1
    out_ep = loop.complete_and_publish(job["id"], str(vid), qa_fn=lambda _p: (True, "ok"))
    assert out_ep["status"] == "blocked_epoch_changed"

    # Correct epoch, failed canary -> blocked
    loop.expected_epoch = um.get_epoch()
    cg.mark_terminal("c_d11", "failed", failure_reason="external_quota_exhausted")
    out_fail = loop.complete_and_publish(job["id"], str(vid), qa_fn=lambda _p: (True, "ok"))
    assert out_fail["status"] == "canary_locked_failed"

    # Missing canary -> blocked
    loop.canary_id = "does_not_exist"
    out_miss = loop.complete_and_publish(job["id"], str(vid), qa_fn=lambda _p: (True, "ok"))
    assert out_miss["status"] == "canary_not_found"


def test_complete_and_publish_revocation_mid_publish_and_no_republish(tmp_path: Path):
    _db, cg, um, adapter, loop, job = _setup_submitted(tmp_path)
    vid = tmp_path / "valid.mp4"
    vid.write_bytes(b"0" * 4096)
    seen = []

    def revoke_after_first(pub_job):
        seen.append(pub_job["platform"])
        if pub_job["platform"] == "fanpage":
            # Force emergency revoke while fanpage is mid-publish!
            um.set_owner("legacy", actor="emergency", allow_with_active=True)
        return {"ok": True, "status": "published", "url": f"https://ok/{pub_job['platform']}"}

    loop.publish_fn = revoke_after_first
    out = loop.complete_and_publish(job["id"], str(vid), platforms=["fanpage", "tiktok", "youtube"], qa_fn=lambda _p: (True, "ok"))
    assert out["status"] == "blocked_not_owner"
    assert seen == ["fanpage"]
    assert out["publish_results"]["fanpage"]["status"] == "published"

    # Restore owner and retry remaining platforms -> fanpage MUST NOT be republished
    um.set_owner("channel_manager", actor="owner")
    loop.publish_fn = lambda j: (seen.append(j["platform"]), {"ok": True, "status": "published"})[1]
    seen.clear()
    loop.complete_and_publish(job["id"], str(vid), platforms=["fanpage", "tiktok", "youtube"], qa_fn=lambda _p: (True, "ok"))
    assert seen == ["tiktok", "youtube"]


def test_reconcile_dispatch_requires_real_file_for_completed(tmp_path: Path):
    a = MuseDispatchAdapter(
        db_path=tmp_path / "rec.db",
        chat_lookup_fn=lambda p: {"key": p},
        muse_send_fn=lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError("drop")),
    )
    with pytest.raises(TimeoutError):
        a({"job_key": "k_r", "profile": "P", "prompt": "go"})

    with pytest.raises(ValueError):
        a.reconcile_dispatch("k_r", "completed", note="claimed done without file")
    with pytest.raises(ValueError):
        a.reconcile_dispatch("k_r", "completed", note="missing file", output_path=str(tmp_path / "no.mp4"))

    ok_file = tmp_path / "done.mp4"
    ok_file.write_bytes(b"data" * 500)
    # Default QA rejects non-video bytes
    with pytest.raises(ValueError):
        a.reconcile_dispatch("k_r", "completed", note="bad bytes", output_path=str(ok_file))
    rec = a.reconcile_dispatch(
        "k_r", "completed", note="verified file", output_path=str(ok_file), qa_fn=lambda _p: (True, "qa_ok")
    )
    assert rec["status"] == "completed" and rec["qa_status"] == "passed"


def test_safe_float_rejects_nan_and_inf_and_zero_audio_duration(tmp_path: Path):
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"0" * 4096)

    class FakeProc:
        returncode = 0
        stderr = ""
        stdout = json.dumps({
            "format": {"duration": "inf", "format_name": "mp4"},
            "streams": [
                {"codec_type": "video", "codec_name": "h264", "duration": "NaN", "width": 1080, "height": 1920},
                {"codec_type": "audio", "codec_name": "aac", "duration": "-inf"},
            ],
        })

    meta = probe_video_metadata(f, ffprobe_bin="ffprobe", run_fn=lambda *_a, **_k: FakeProc())
    assert meta["duration"] == 0.0 and math.isfinite(meta["duration"])
    assert meta["audio_duration"] == 0.0 and math.isfinite(meta["audio_duration"])

    ok, why = validate_video_qa(
        f,
        probe_fn=lambda _p: {"error": "", "has_video": True, "has_audio": True, "duration": 30.0, "video_duration": 30.0, "audio_duration": 0.0},
    )
    assert ok is False and "qa_invalid_audio_duration" in why

    # Non-numeric duration / audio_duration from custom probe_fn fail closed (no unhandled ValueError)
    ok_nd, why_nd = validate_video_qa(
        f,
        probe_fn=lambda _p: {"error": "", "has_video": True, "has_audio": True, "duration": "not-a-number"},
    )
    assert ok_nd is False and "qa_invalid_duration" in why_nd

    ok_na, why_na = validate_video_qa(
        f,
        probe_fn=lambda _p: {"error": "", "has_video": True, "has_audio": True, "duration": 30.0, "audio_duration": "bad"},
    )
    assert ok_na is False and "qa_invalid_audio_duration" in why_na
