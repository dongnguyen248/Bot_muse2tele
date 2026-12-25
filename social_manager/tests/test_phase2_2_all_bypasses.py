# -*- coding: utf-8 -*-
"""
Phase 2.2 — Complete All Remaining Publishing Bypasses tests.
All external actions mocked or blocked before network/browser.
Zero real Muse credits, zero real social publishing.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from social_manager.publishing_guard import (
    EXIT_POLICY_BLOCKED,
    PublishingPolicyGuard,
    audit_policy_decision,
    enforce_cli_policy_guard,
    resolve_topic_from_kit,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent

SAMPLE_POST_MAP = {
    "channel_topics": {
        "fanpage:1449298061607830": ["daily-home-fit"],
        "tiktok:dong.nguyen648": ["daily-home-fit"],
        "youtube:Fitnesstrainer-u9o": ["daily-home-fit"],
        "fb_personal:Lieu Nhu Yen": ["daily-home-fit"],
    }
}


def _write_post_map(tmp_path: Path, data: dict | None = None) -> Path:
    p = tmp_path / "post_map.json"
    p.write_text(json.dumps(data if data is not None else SAMPLE_POST_MAP), encoding="utf-8")
    return p


def test_audit_policy_decision_writes_secret_free_jsonl(tmp_path: Path) -> None:
    log_path = tmp_path / "policy_audit.jsonl"
    verdict = {
        "allowed": False,
        "status": "BLOCKED",
        "reason_code": "topic_route_mismatch",
        "detail": "life-philosophy not allowed on daily-home-fit",
        "resolved_category": "life-philosophy",
        "checked_destinations": ["tiktok:dong.nguyen648"],
    }
    event = audit_policy_decision(
        verdict,
        source="test_suite",
        correlation_id="corr-123",
        external_action_attempted=False,
        log_path=log_path,
    )
    assert log_path.is_file()
    raw_lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(raw_lines) == 1
    parsed = json.loads(raw_lines[0])
    assert parsed == event
    assert parsed["correlation_id"] == "corr-123"
    assert parsed["result"] == "BLOCKED"
    assert parsed["reason_code"] == "topic_route_mismatch"
    assert parsed["external_action_attempted"] is False
    for forbidden_key in ("token", "cookie", "password", "secret", "api_key"):
        assert forbidden_key not in parsed


def test_resolve_topic_from_kit_reads_adjacent_json(tmp_path: Path) -> None:
    media = tmp_path / "sample_video.mp4"
    media.write_bytes(b"")
    kit = tmp_path / "sample_video.kit.json"
    kit.write_text(json.dumps({"topic": "life-philosophy"}), encoding="utf-8")
    assert resolve_topic_from_kit(media) == "life-philosophy"

    missing = tmp_path / "no_kit.mp4"
    missing.write_bytes(b"")
    assert resolve_topic_from_kit(missing) == ""


def test_enforce_cli_policy_guard_matrix(tmp_path: Path) -> None:
    pm = _write_post_map(tmp_path)
    audit_log = tmp_path / "audit.jsonl"

    # Mismatch: life-philosophy -> daily-home-fit
    v_mismatch = enforce_cli_policy_guard(
        "tiktok", "dong.nguyen648", "life-philosophy", post_map_path=pm, audit_log_path=audit_log
    )
    assert v_mismatch["allowed"] is False
    assert v_mismatch["reason_code"] == "topic_route_mismatch"

    # Missing topic
    v_missing_topic = enforce_cli_policy_guard(
        "youtube", "Fitnesstrainer-u9o", "", post_map_path=pm, audit_log_path=audit_log
    )
    assert v_missing_topic["allowed"] is False
    assert v_missing_topic["reason_code"] == "missing_topic"

    # Missing destination
    v_missing_dest = enforce_cli_policy_guard(
        "tiktok", "", "daily-home-fit", post_map_path=pm, audit_log_path=audit_log
    )
    assert v_missing_dest["allowed"] is False
    assert v_missing_dest["reason_code"] == "missing_destination"

    # Unknown channel mapping
    v_unknown = enforce_cli_policy_guard(
        "fanpage", "999999999", "daily-home-fit", post_map_path=pm, audit_log_path=audit_log
    )
    assert v_unknown["allowed"] is False
    assert v_unknown["reason_code"] == "unknown_channel_mapping"

    # Missing post_map.json -> fail closed
    v_no_file = enforce_cli_policy_guard(
        "tiktok", "dong.nguyen648", "daily-home-fit", post_map_path=tmp_path / "nope.json", audit_log_path=audit_log
    )
    assert v_no_file["allowed"] is False
    assert v_no_file["reason_code"] == "policy_unavailable"

    # Compatible route -> ALLOWED
    v_ok = enforce_cli_policy_guard(
        "tiktok", "dong.nguyen648", "daily-home-fit", post_map_path=pm, audit_log_path=audit_log
    )
    assert v_ok["allowed"] is True
    assert v_ok["reason_code"] == "routes_compatible"


def _import_auto_post():
    social_post_dir = str(REPO_ROOT / "social_post")
    if social_post_dir not in sys.path:
        sys.path.insert(0, social_post_dir)
    import auto_post  # type: ignore

    return auto_post


def test_auto_post_policy_check_blocks_mismatches_and_skips_readonly(tmp_path: Path) -> None:
    auto_post = _import_auto_post()
    pm = _write_post_map(tmp_path)

    # Read-only / dry-run flags are skipped
    for args in (
        ["fanpage_post.py", "--list-pages"],
        ["tiktok_post.py", "--check-account"],
        ["youtube_post.py", "--list-channels"],
        ["tiktok_post.py", "--folder", "x", "--file", "a.mp4", "--no-post"],
        ["fb_personal_post.py", "--profile", "Lieu Nhu Yen", "--video", "a.mp4", "--dry-run"],
        ["fanpage_post.py", "--login"],
    ):
        allowed, reason = auto_post._check_policy_before_subprocess(args, post_map_path=pm)
        assert allowed is True, f"Expected readonly skip for {args}, got {reason}"

    # TikTok mismatch blocked
    ok, reason = auto_post._check_policy_before_subprocess(
        ["tiktok_post.py", "--folder", str(tmp_path), "--file", "v.mp4",
         "--expect-account", "dong.nguyen648", "--topic", "life-philosophy"],
        post_map_path=pm,
    )
    assert ok is False
    assert "topic_route_mismatch" in reason

    # YouTube mismatch blocked
    ok, reason = auto_post._check_policy_before_subprocess(
        ["youtube_post.py", "--folder", str(tmp_path), "--file", "v.mp4",
         "--expect-channel", "Fitnesstrainer-u9o", "--topic", "life-philosophy"],
        post_map_path=pm,
    )
    assert ok is False
    assert "topic_route_mismatch" in reason

    # FB personal mismatch blocked
    ok, reason = auto_post._check_policy_before_subprocess(
        ["fb_personal_post.py", "--profile", "Lieu Nhu Yen", "--video", "v.mp4", "--topic", "life-philosophy"],
        post_map_path=pm,
    )
    assert ok is False
    assert "topic_route_mismatch" in reason

    # Multi-job fanpage plan: job 0 valid, job 1 mismatched -> ENTIRE plan blocked
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(
        json.dumps({
            "jobs": [
                {"asset_id": "1449298061607830", "video": "a.mp4", "topic": "daily-home-fit"},
                {"asset_id": "1449298061607830", "video": "b.mp4", "topic": "life-philosophy"},
            ]
        }),
        encoding="utf-8",
    )
    ok, reason = auto_post._check_policy_before_subprocess(
        ["fanpage_post.py", "--plan", str(plan_file)],
        post_map_path=pm,
    )
    assert ok is False
    assert "topic_route_mismatch" in reason

    # Compatible TikTok call -> allowed
    ok, reason = auto_post._check_policy_before_subprocess(
        ["tiktok_post.py", "--folder", str(tmp_path), "--file", "v.mp4",
         "--expect-account", "dong.nguyen648", "--topic", "daily-home-fit"],
        post_map_path=pm,
    )
    assert ok is True
    assert reason == ""


def test_auto_post_run_script_returns_12_without_spawning_subprocess() -> None:
    auto_post = _import_auto_post()
    with patch("subprocess.Popen") as mock_popen:
        rc = auto_post.run_script([
            "tiktok_post.py", "--folder", "/tmp", "--file", "v.mp4",
            "--expect-account", "dong.nguyen648", "--topic", "life-philosophy",
        ])
    assert rc == EXIT_POLICY_BLOCKED
    assert "POLICY_BLOCKED:" in auto_post.LAST_OUTPUT
    mock_popen.assert_not_called()


@pytest.mark.parametrize(
    "script,extra_args",
    [
        ("tiktok_post.py", ["--profile", "Lieu Nhu Yen", "--folder", "/tmp", "--file", "v.mp4", "--expect-account", "dong.nguyen648"]),
        ("youtube_post.py", ["--profile", "Lieu Nhu Yen", "--folder", "/tmp", "--file", "v.mp4", "--expect-channel", "Fitnesstrainer-u9o"]),
        ("fanpage_post.py", ["--profile", "Lieu Nhu Yen", "--plan", "__PLAN__"]),
        ("fb_personal_post.py", ["--profile", "Lieu Nhu Yen", "--video", "/tmp/v.mp4"]),
    ],
)
def test_direct_cli_blocks_missing_or_mismatched_topic_exit_12(
    tmp_path: Path, script: str, extra_args: list[str]
) -> None:
    if "__PLAN__" in extra_args:
        plan = tmp_path / "plan.json"
        plan.write_text(
            json.dumps({"jobs": [{"asset_id": "1449298061607830", "video": "v.mp4", "topic": "life-philosophy"}]}),
            encoding="utf-8",
        )
        args = [str(plan) if x == "__PLAN__" else x for x in extra_args]
    else:
        args = list(extra_args)

    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "social_post" / script), *args],
        cwd=str(REPO_ROOT / "social_post"),
        capture_output=True,
        text=True,
        timeout=20,
    )
    if proc.returncode != EXIT_POLICY_BLOCKED:
        # fb_personal_post may fail earlier if optional deps (playwright) are absent in test venv
        if "ModuleNotFoundError" in (proc.stderr or ""):
            pytest.skip(f"Optional runtime dependency missing for {script}: {proc.stderr.strip().splitlines()[-1]}")
    assert proc.returncode == EXIT_POLICY_BLOCKED, f"{script} returned {proc.returncode}: {proc.stderr}"
    assert "POLICY_BLOCKED" in proc.stderr


def test_manual_review_card_validates_before_mutating_state() -> None:
    src = (REPO_ROOT / "muse_telebot" / "muse_telebot.py").read_text(encoding="utf-8")
    start = src.index("def review_card_decide(c, action, rid):")
    block = src[start : start + 4500]
    guard_pos = block.index("PublishingPolicyGuard.validate(")
    audit_pos = block.index("audit_policy_decision(")
    take_pos = block.index("def take(state):")
    assert guard_pos < take_pos
    assert audit_pos < take_pos
    assert 'source="manual_review_card"' in block
    assert "if action in (\"go\", \"gt\"):" in block

    # Verify policy outcome directly for mismatched manual approval
    verdict = PublishingPolicyGuard.validate(
        content_category="life-philosophy",
        destination={"tiktok": ["dong.nguyen648"]},
        channel_topic_mapping=SAMPLE_POST_MAP["channel_topics"],
    )
    assert verdict["allowed"] is False
    assert verdict["reason_code"] == "topic_route_mismatch"


def test_direct_python_import_run_blocks_all_four_scripts(tmp_path: Path) -> None:
    """Phase 2.2+: Direct Python imports of *_post.py:run() cannot bypass PublishingPolicyGuard."""
    import types

    social_post_dir = str(REPO_ROOT / "social_post")
    if social_post_dir not in sys.path:
        sys.path.insert(0, social_post_dir)
    pm = _write_post_map(tmp_path)

    import fanpage_post  # type: ignore
    import fb_personal_post  # type: ignore
    import tiktok_post  # type: ignore
    import youtube_post  # type: ignore

    # 1. fanpage_post.run() blocks mismatched job (and never opens FoxProfileBrowser)
    plan = tmp_path / "fp_plan.json"
    plan.write_text(
        json.dumps({"jobs": [{"asset_id": "1449298061607830", "video": "v.mp4", "topic": "life-philosophy"}]}),
        encoding="utf-8",
    )
    fp_args = types.SimpleNamespace(
        profile="Lieu Nhu Yen",
        plan=str(plan),
        list_pages=False,
        no_post=False,
        comment=False,
        topic="",
        post_map_path=pm,
    )
    with patch.object(fanpage_post, "FoxProfileBrowser") as mock_fp_browser:
        rc_fp = fanpage_post.run(fp_args)
    assert rc_fp == EXIT_POLICY_BLOCKED
    mock_fp_browser.assert_not_called()

    # 2. fb_personal_post.run() blocks mismatched topic before touching emergency stop / browser
    rc_fbp = fb_personal_post.run(
        profile="Lieu Nhu Yen",
        video_path=tmp_path / "v.mp4",
        topic="life-philosophy",
        post_map_path=pm,
    )
    assert rc_fbp == EXIT_POLICY_BLOCKED

    # 3. tiktok_post.run() blocks mismatched topic before opening FoxSession
    with patch.object(tiktok_post, "FoxSession") as mock_tt_session:
        rc_tt = tiktok_post.run(
            folder=str(tmp_path),
            file="v.mp4",
            profile="Lieu Nhu Yen",
            expect_account="dong.nguyen648",
            topic="life-philosophy",
            post_map_path=pm,
        )
    assert rc_tt == EXIT_POLICY_BLOCKED
    mock_tt_session.assert_not_called()

    # 4. youtube_post.run() blocks mismatched topic before opening FoxSession
    yt_args = types.SimpleNamespace(
        profile="Lieu Nhu Yen",
        folder=str(tmp_path),
        file="v.mp4",
        thumbs=[],
        list_channels=False,
        thumbs_only="",
        no_post=False,
        expect_channel="Fitnesstrainer-u9o",
        topic="life-philosophy",
        post_map_path=pm,
    )
    with patch.object(youtube_post, "FoxSession") as mock_yt_session:
        rc_yt = youtube_post.run(yt_args)
    assert rc_yt == EXIT_POLICY_BLOCKED
    mock_yt_session.assert_not_called()

