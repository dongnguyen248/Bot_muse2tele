# -*- coding: utf-8 -*-
"""Stage D.8 tests — 30-second video standard, QA duration tolerance, and continuation readiness."""

from __future__ import annotations

import json
from pathlib import Path

from social_manager.canary_guard import CanaryGuard
from social_manager.content_strategy import (
    DEFAULT_CONFIG,
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MIN_DURATION_SECONDS,
    DEFAULT_TARGET_DURATION_SECONDS,
    build_category_prompt,
)
from social_manager.muse_dispatch import build_continuation_prompt
from social_manager.unified_orchestrator import validate_video_qa


def _make_vid(tmp_path: Path, name: str = "final.mp4") -> Path:
    p = tmp_path / name
    p.write_bytes(b"0" * 4096)
    return p


def test_default_duration_constants_and_example_config():
    assert DEFAULT_TARGET_DURATION_SECONDS == 30
    assert DEFAULT_MIN_DURATION_SECONDS == 28
    assert DEFAULT_MAX_DURATION_SECONDS == 32
    assert DEFAULT_CONFIG["target_duration_seconds"] == 30
    assert DEFAULT_CONFIG["min_duration_seconds"] == 28
    assert DEFAULT_CONFIG["max_duration_seconds"] == 32

    ex = json.loads((Path(__file__).resolve().parent.parent / "channel_manager.example.json").read_text(encoding="utf-8"))
    assert ex["target_duration_seconds"] == 30
    assert ex["min_duration_seconds"] == 28
    assert ex["max_duration_seconds"] == 32


def test_prompt_uses_30s_default_and_respects_explicit_override():
    p30 = build_category_prompt("Lieu Nhu Yen", "life_philosophy", "Quiet discipline", "Life Philosophy")
    assert "target 30s" in p30
    assert "28-32s" in p30
    assert "24-30s closing" in p30
    assert "do NOT stretch shorter clips" in p30

    p45 = build_category_prompt(
        "Lieu Nhu Yen", "fitness", "Mobility", "Daily Home Fit", target_duration_seconds=45
    )
    assert "target 45s" in p45
    assert "43-47s" in p45


def test_continuation_prompt_preserves_parent_and_targets_30s():
    cp = build_continuation_prompt(
        theme="Quiet Discipline Builds Lasting Freedom",
        missing_scenes=["journal page", "tree-lined path"],
        original_job_key="Lieu Nhu Yen:daily:2026-12-23",
        original_correlation_id="muse-24dc56cbae36",
    )
    assert "target ~30s" in cp
    assert "Lieu Nhu Yen:daily:2026-12-23" in cp
    assert "muse-24dc56cbae36" in cp
    assert "Do NOT regenerate completed scenes" in cp


def test_qa_duration_bounds_and_draft_rejection(tmp_path: Path):
    final = _make_vid(tmp_path, "quiet-discipline-final.mp4")
    draft = _make_vid(tmp_path, "quiet-discipline-draft.mp4")

    # Draft always rejected even if duration were 30s
    ok_d, note_d = validate_video_qa(draft, probe_fn=lambda _p: {"duration": 30.0, "has_video": True, "has_audio": True})
    assert ok_d is False and "qa_draft_not_allowed" in note_d

    # Valid inside 28-32s
    ok_28, _ = validate_video_qa(final, probe_fn=lambda _p: {"duration": 28.0, "has_video": True, "has_audio": True})
    ok_30, note_30 = validate_video_qa(final, probe_fn=lambda _p: {"duration": 30.4, "has_video": True, "has_audio": True})
    ok_32, _ = validate_video_qa(final, probe_fn=lambda _p: {"duration": 32.0, "has_video": True, "has_audio": True})
    assert ok_28 and ok_30 and ok_32 and "30.40s" in note_30

    # Rejected outside 28-32s
    ok_short, note_short = validate_video_qa(final, probe_fn=lambda _p: {"duration": 10.8, "has_video": True, "has_audio": True})
    ok_long, note_long = validate_video_qa(final, probe_fn=lambda _p: {"duration": 35.0, "has_video": True, "has_audio": True})
    assert ok_short is False and "qa_duration_too_short" in note_short
    assert ok_long is False and "qa_duration_too_long" in note_long

    # Audio required by default
    ok_no_audio, note_na = validate_video_qa(
        final, probe_fn=lambda _p: {"duration": 30.0, "has_video": True, "has_audio": False}
    )
    assert ok_no_audio is False and "qa_missing_audio_stream" in note_na

    # Zero/invalid duration rejected (fail-closed)
    ok_zero, note_zero = validate_video_qa(
        final, probe_fn=lambda _p: {"duration": 0.0, "has_video": True, "has_audio": True}
    )
    assert ok_zero is False and "qa_invalid_duration" in note_zero

    # Short override <24s scales scene timestamps without inverted ranges
    p15 = build_category_prompt("Lieu Nhu Yen", "fitness", "Quick stretch", "Daily Home Fit", target_duration_seconds=15)
    assert "0-2s hook" in p15 and "12-15s closing" in p15

    # Decode failure rejected
    ok_err, note_err = validate_video_qa(final, probe_fn=lambda _p: {"error": "ffprobe_exit_1"})
    assert ok_err is False and "qa_probe_error" in note_err


def test_quota_exhausted_canary_stays_locked_and_no_retry(tmp_path: Path):
    db = tmp_path / "d8.db"
    cg = CanaryGuard(db)
    cg.arm("canary_d7_20261223_01", "Lieu Nhu Yen")
    assert cg.try_claim("canary_d7_20261223_01", "Lieu Nhu Yen:daily:2026-12-23")["allowed"] is True
    cg.mark_terminal("canary_d7_20261223_01", "failed", failure_reason="external_quota_exhausted")
    assert cg.try_claim("canary_d7_20261223_01", "Lieu Nhu Yen:daily:2026-12-23")["allowed"] is False
    assert cg.try_claim("canary_d7_20261223_01", "Lieu Nhu Yen:daily:2026-12-24")["allowed"] is False
