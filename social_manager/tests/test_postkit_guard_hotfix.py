# -*- coding: utf-8 -*-
"""
Regression tests for Production POSTKIT / PublishingPolicyGuard contract hotfix.
Uses copies of the exact production .post.json schema (`topic`: "Life Philosophy" / "Daily Home Fit").
"""

from __future__ import annotations

import json
from pathlib import Path

from social_manager.publishing_guard import (
    PublishingPolicyGuard,
    enforce_cli_policy_guard,
    resolve_topic_from_kit,
)
from social_manager.publishing_manager import classify_exit_code

SHARED_TOPICS = {
    "fanpage:1449298061607830": ["daily-home-fit", "life-philosophy"],
    "tiktok:dong.nguyen648": ["daily-home-fit", "life-philosophy"],
    "youtube:Fitnesstrainer-u9o": ["daily-home-fit", "life-philosophy"],
}

PROD_LIFE_POST_JSON = {
    "kit_id": "KF17EA2",
    "topic": "Life Philosophy",
    "title": "Small Habits Quietly Change a Year",
    "source": "Lieu Nhu Yen",
    "at": "2026-12-25 09:42",
}

PROD_FIT_POST_JSON = {
    "kit_id": "K5BD690",
    "topic": "Daily Home Fit",
    "title": "30-Second Beginner Bodyweight Squat Form Check",
    "source": "Lieu Nhu Yen",
    "at": "2026-12-25 23:17",
}


def test_post_json_resolves_fitness_and_life_philosophy(tmp_path: Path) -> None:
    fit_vid = tmp_path / "30-second-beginner-bodyweight-squat-form-check.mp4"
    fit_vid.write_bytes(b"")
    fit_vid.with_suffix(".post.json").write_text(json.dumps(PROD_FIT_POST_JSON), encoding="utf-8")
    assert resolve_topic_from_kit(fit_vid) == "daily-home-fit"

    life_vid = tmp_path / "small-habits-quietly-change-a-year.mp4"
    life_vid.write_bytes(b"")
    life_vid.with_suffix(".post.json").write_text(json.dumps(PROD_LIFE_POST_JSON), encoding="utf-8")
    assert resolve_topic_from_kit(life_vid) == "life-philosophy"


def test_kit_json_still_works(tmp_path: Path) -> None:
    v = tmp_path / "legacy.mp4"
    v.write_bytes(b"")
    v.with_suffix(".kit.json").write_text(json.dumps({"topic": "Life Philosophy"}), encoding="utf-8")
    assert resolve_topic_from_kit(v) == "life-philosophy"


def test_missing_malformed_absent_invalid_and_conflicting_fail_closed(tmp_path: Path) -> None:
    # 1. Missing both files
    v_missing = tmp_path / "missing.mp4"
    v_missing.write_bytes(b"")
    assert resolve_topic_from_kit(v_missing) == ""

    # 2. Malformed JSON
    v_bad = tmp_path / "bad.mp4"
    v_bad.write_bytes(b"")
    v_bad.with_suffix(".post.json").write_text("{not valid json", encoding="utf-8")
    assert resolve_topic_from_kit(v_bad) == ""

    # 3. Missing topic field
    v_notopic = tmp_path / "notopic.mp4"
    v_notopic.write_bytes(b"")
    v_notopic.with_suffix(".post.json").write_text(json.dumps({"title": "No topic", "source": "Lieu Nhu Yen"}), encoding="utf-8")
    assert resolve_topic_from_kit(v_notopic) == ""

    # 4. Invalid/unknown topic
    v_inv = tmp_path / "invalid.mp4"
    v_inv.write_bytes(b"")
    v_inv.with_suffix(".post.json").write_text(json.dumps({"topic": "crypto-trading"}), encoding="utf-8")
    assert resolve_topic_from_kit(v_inv) == ""

    # 5. Conflicting .post.json and .kit.json -> fail closed
    v_conf = tmp_path / "conflict.mp4"
    v_conf.write_bytes(b"")
    v_conf.with_suffix(".post.json").write_text(json.dumps({"topic": "Life Philosophy"}), encoding="utf-8")
    v_conf.with_suffix(".kit.json").write_text(json.dumps({"topic": "Daily Home Fit"}), encoding="utf-8")
    assert resolve_topic_from_kit(v_conf) == ""


def test_profile_name_never_infers_topic(tmp_path: Path) -> None:
    pm = tmp_path / "post_map.json"
    pm.write_text(json.dumps({"channel_topics": SHARED_TOPICS}), encoding="utf-8")
    vid = tmp_path / "no_meta.mp4"
    vid.write_bytes(b"")
    v = enforce_cli_policy_guard(
        "tiktok", "dong.nguyen648", "", media_path=vid, post_map_path=pm, audit_log_path=tmp_path / "a.jsonl"
    )
    assert v["allowed"] is False
    assert v["reason_code"] == "missing_topic"


def test_enforce_cli_policy_guard_allows_prod_post_json_on_shared_channels(tmp_path: Path) -> None:
    pm = tmp_path / "post_map.json"
    pm.write_text(json.dumps({"channel_topics": SHARED_TOPICS}), encoding="utf-8")
    vid = tmp_path / "small-habits-quietly-change-a-year.mp4"
    vid.write_bytes(b"")
    vid.with_suffix(".post.json").write_text(json.dumps(PROD_LIFE_POST_JSON), encoding="utf-8")
    for plat, cid in (
        ("fanpage", "1449298061607830"),
        ("tiktok", "dong.nguyen648"),
        ("youtube", "Fitnesstrainer-u9o"),
    ):
        v = enforce_cli_policy_guard(
            plat, cid, "", media_path=vid, post_map_path=pm, audit_log_path=tmp_path / "a.jsonl"
        )
        assert v["allowed"] is True, f"Expected ALLOWED for {plat}:{cid}, got {v}"


def test_exit_code_12_classification_typed_and_fail_closed() -> None:
    # Guaranteed preflight block (stamped POLICY_BLOCKED) -> failed / policy_blocked_preflight
    r_pre = classify_exit_code(12, "POLICY_BLOCKED (missing_topic): Content topic/category is missing")
    assert r_pre["ok"] is False
    assert r_pre["status"] == "failed"
    assert r_pre["reason_code"] == "policy_blocked_preflight"

    # Ambiguous exit 12 without POLICY_BLOCKED marker -> stays uncertain!
    r_amb = classify_exit_code(12, "some unexpected crash after upload")
    assert r_amb["ok"] is False
    assert r_amb["status"] == "uncertain"
    assert "ambiguous_exit_12" in r_amb["error"]
