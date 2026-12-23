# -*- coding: utf-8 -*-
"""Stage D.9 tests — fail-closed video QA, real FFmpeg/FFprobe integration, and publishing gate."""

from __future__ import annotations

import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest

from social_manager.canary_guard import CanaryGuard
from social_manager.muse_dispatch import MuseDispatchAdapter
from social_manager.unified_orchestrator import StageDOrchestratorLoop, UnifiedChannelManager
from social_manager.video_qa import probe_video_metadata, validate_video_qa


def _gen_mp4(path: Path, duration: float, *, with_audio: bool = True, width: int = 360, height: int = 640) -> Path:
    """Generates a deterministic local test MP4 using real ffmpeg (zero Muse quota)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg not installed in this environment")
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"color=c=black:s={width}x{height}:d={duration}:r=15",
    ]
    if with_audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p"]
    if with_audio:
        cmd += ["-c:a", "aac", "-shortest"]
    cmd += ["-movflags", "+faststart", str(path)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, shell=False)
    assert proc.returncode == 0, proc.stderr
    return path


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


def test_real_ffmpeg_ffprobe_integration_all_duration_and_audio_cases(tmp_path: Path):
    """REAL binary integration tests (requires ffmpeg + ffprobe installed)."""
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("ffmpeg/ffprobe not installed")

    v30 = _gen_mp4(tmp_path / "valid_30s.mp4", 30.0, with_audio=True)
    meta = probe_video_metadata(v30)
    assert meta["error"] == ""
    assert meta["has_video"] is True and meta["has_audio"] is True
    assert 29.5 <= meta["duration"] <= 30.5
    assert meta["width"] == 360 and meta["height"] == 640
    ok, note = validate_video_qa(v30, require_vertical=True)
    assert ok is True and "qa_ok:" in note

    # 27s -> FAIL
    v27 = _gen_mp4(tmp_path / "short_27s.mp4", 27.0, with_audio=True)
    ok27, n27 = validate_video_qa(v27)
    assert ok27 is False and "qa_duration_too_short" in n27

    # 33s -> FAIL
    v33 = _gen_mp4(tmp_path / "long_33s.mp4", 33.0, with_audio=True)
    ok33, n33 = validate_video_qa(v33)
    assert ok33 is False and "qa_duration_too_long" in n33

    # 30s without audio -> FAIL
    v_no_audio = _gen_mp4(tmp_path / "silent_30s.mp4", 30.0, with_audio=False)
    ok_na, n_na = validate_video_qa(v_no_audio, require_audio=True)
    assert ok_na is False and "qa_missing_audio_stream" in n_na

    # Draft filename even with valid 30s MP4 -> FAIL
    vdraft = _gen_mp4(tmp_path / "final-draft.mp4", 30.0, with_audio=True)
    ok_d, n_d = validate_video_qa(vdraft)
    assert ok_d is False and "qa_draft_not_allowed" in n_d

    # Shell injection characters in filename handled safely with shell=False
    v_weird = _gen_mp4(tmp_path / "clip $(echo pwned).mp4", 30.0, with_audio=True)
    ok_w, _ = validate_video_qa(v_weird)
    assert ok_w is True


def test_fail_closed_errors_missing_ffprobe_timeout_corrupt_empty(tmp_path: Path):
    f = tmp_path / "clip.mp4"
    f.write_bytes(b"0" * 4096)

    # Missing file -> FAIL
    ok, why = validate_video_qa(tmp_path / "nope.mp4")
    assert ok is False and "qa_file_not_found" in why

    # Empty file -> FAIL
    empty = tmp_path / "empty.mp4"
    empty.write_bytes(b"")
    ok, why = validate_video_qa(empty)
    assert ok is False and "qa_empty_file" in why

    # Missing ffprobe executable -> STRICT FAIL-CLOSED (never qa_ok_no_ffprobe!)
    res_missing = probe_video_metadata(f, ffprobe_bin="")
    assert res_missing["error"] == "ffprobe_not_found"
    ok, why = validate_video_qa(f, probe_fn=lambda p: probe_video_metadata(p, ffprobe_bin=""))
    assert ok is False and "ffprobe_not_found" in why
    assert "qa_ok_no_ffprobe" not in why

    # Probe returns None -> FAIL
    ok, why = validate_video_qa(f, probe_fn=lambda _p: None)
    assert ok is False and why == "qa_probe_unavailable"

    # FFprobe timeout -> FAIL
    def timeout_run(*_a, **_k):
        raise subprocess.TimeoutExpired(cmd="ffprobe", timeout=5)

    res_to = probe_video_metadata(f, ffprobe_bin="ffprobe", timeout=5, run_fn=timeout_run)
    assert "ffprobe_timeout" in res_to["error"]
    ok, why = validate_video_qa(f, probe_fn=lambda _p: res_to)
    assert ok is False and "ffprobe_timeout" in why

    # Malformed JSON -> FAIL
    class FakeProc:
        returncode = 0
        stdout = "{not valid json"
        stderr = ""

    res_bad = probe_video_metadata(f, ffprobe_bin="ffprobe", run_fn=lambda *_a, **_k: FakeProc())
    assert res_bad["error"] == "ffprobe_invalid_json"

    # Missing video stream -> FAIL
    ok, why = validate_video_qa(f, probe_fn=lambda _p: {"error": "", "has_video": False, "has_audio": True, "duration": 30.0})
    assert ok is False and why == "qa_missing_video_stream"

    # A/V duration mismatch -> FAIL
    ok, why = validate_video_qa(
        f,
        probe_fn=lambda _p: {"error": "", "has_video": True, "has_audio": True, "duration": 30.0, "video_duration": 30.0, "audio_duration": 10.0},
    )
    assert ok is False and "qa_av_duration_mismatch" in why

    # Corrupt MP4 -> FAIL
    if shutil.which("ffprobe"):
        ok, why = validate_video_qa(f)
        assert ok is False and "qa_probe_error" in why


def test_failed_qa_blocks_all_platform_publishing(tmp_path: Path):
    db = tmp_path / "gate.db"
    cg = CanaryGuard(db)
    cg.arm("c_gate", "Lieu Nhu Yen")
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path, strategy_config=_strategy_cfg())
    um.set_owner("channel_manager", actor="owner")
    adapter = MuseDispatchAdapter(db_path=db, chat_lookup_fn=lambda p: {"key": p}, muse_send_fn=lambda *_a, **_k: (True, "ok"))

    published = []
    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True, "min_duration_seconds": 28, "max_duration_seconds": 32},
        dispatch_fn=adapter,
        publish_fn=lambda j: (published.append(j["platform"]), {"ok": True})[1],
        canary_guard=cg,
        canary_id="c_gate",
    )
    res = loop.tick(now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))
    job = res["cycle"]["job"]
    draft = tmp_path / "quiet-discipline-draft.mp4"
    draft.write_bytes(b"0" * 4096)
    out = loop.complete_and_publish(job["id"], str(draft))
    assert out["status"] == "failed"
    assert published == []
    assert um.publisher.list_jobs() == []
    assert cg.get("c_gate")["state"] == "failed"
