# -*- coding: utf-8 -*-
"""Stage D.7-R2 tests — quota-aware recovery, draft detection, bounded media retry, continuation."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from social_manager.canary_guard import CanaryGuard
from social_manager.muse_dispatch import MuseDispatchAdapter, build_continuation_prompt, is_draft_media


def test_external_quota_exhaustion_closes_canary_and_preserves_history(tmp_path: Path):
    db = tmp_path / "d7r2.db"
    cg = CanaryGuard(db)
    cg.arm("canary_d7_20261223_01", "Lieu Nhu Yen", max_jobs=1, armed_by="owner")
    assert cg.try_claim("canary_d7_20261223_01", "Lieu Nhu Yen:daily:2026-12-23")["allowed"] is True

    adapter = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": p},
        muse_send_fn=lambda *_a, **_k: (True, "accepted"),
    )
    assert adapter({
        "job_key": "Lieu Nhu Yen:daily:2026-12-23",
        "profile": "Lieu Nhu Yen",
        "prompt": "Make video",
        "correlation_id": "muse-24dc56cbae36",
    }) is True
    adapter.mark_generating("Lieu Nhu Yen:daily:2026-12-23", note="ETA 20m")

    # Confirmed external quota failure (NOT uncertain!)
    rec = adapter.mark_external_failure(
        "Lieu Nhu Yen:daily:2026-12-23",
        "external_quota_exhausted",
        note="Muse weekly video limit hit at clip 2; 10.8s draft only",
    )
    assert rec["status"] == "failed"
    assert rec["failure_reason"] == "external_quota_exhausted"
    assert rec["correlation_id"] == "muse-24dc56cbae36"

    closed = cg.mark_terminal(
        "canary_d7_20261223_01",
        "failed",
        failure_reason="external_quota_exhausted",
        note="Weekly quota exhausted",
    )
    assert closed["state"] == "failed"
    assert closed["failure_reason"] == "external_quota_exhausted"
    assert closed["closed_at"] != ""

    # Cannot reuse old canary ID or claim another job on it
    with pytest.raises(ValueError):
        cg.arm("canary_d7_20261223_01", "Lieu Nhu Yen")
    assert cg.try_claim("canary_d7_20261223_01", "Lieu Nhu Yen:daily:2026-12-24")["allowed"] is False


def test_draft_vs_final_media_detection():
    assert is_draft_media("quiet-discipline-builds-lasting-freedom-draft.mp4") is True
    assert is_draft_media("Open animated video clip_preview.mp4") is True
    assert is_draft_media("video_ban_nhap.mp4") is True
    assert is_draft_media("quiet-discipline-builds-lasting-freedom-final.mp4") is False
    assert is_draft_media("20-second-wall-push-up-workout.mp4") is False


def test_continuation_prompt_and_new_canary_without_duplicate(tmp_path: Path):
    db = tmp_path / "d7r2_cont.db"
    cg = CanaryGuard(db)
    # Closed parent canary
    cg.arm("canary_old", "Lieu Nhu Yen")
    cg.try_claim("canary_old", "Lieu Nhu Yen:daily:2026-12-23")
    cg.mark_terminal("canary_old", "failed", failure_reason="external_quota_exhausted")

    # Continuation uses NEW canary ID (max_jobs=1) and links parent_job_key
    cg.arm("canary_cont_01", "Lieu Nhu Yen", max_jobs=1, note="Resume after quota reset")
    prompt = build_continuation_prompt(
        theme="Quiet Discipline Builds Lasting Freedom",
        missing_scenes=["sitting writing a journal page", "walking on a tree-lined path"],
        character_block="Lieu Nhu Yen locked character",
        original_job_key="Lieu Nhu Yen:daily:2026-12-23",
        original_correlation_id="muse-24dc56cbae36",
    )
    assert "Do NOT regenerate completed scenes" in prompt
    assert "Quiet Discipline Builds Lasting Freedom" in prompt
    assert "muse-24dc56cbae36" in prompt

    sent = []
    adapter = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": p},
        muse_send_fn=lambda c, p, *, seen, files=None: (sent.append(p), (True, "ok"))[1],
    )
    cont_key = "Lieu Nhu Yen:cont:2026-12-23:1"
    assert cg.try_claim("canary_cont_01", cont_key)["allowed"] is True
    assert adapter({
        "job_key": cont_key,
        "parent_job_key": "Lieu Nhu Yen:daily:2026-12-23",
        "profile": "Lieu Nhu Yen",
        "prompt": prompt,
    }) is True
    assert adapter.get_record(cont_key)["parent_job_key"] == "Lieu Nhu Yen:daily:2026-12-23"
    # Duplicate continuation dispatch is blocked
    assert adapter({
        "job_key": cont_key,
        "profile": "Lieu Nhu Yen",
        "prompt": prompt,
    }) is False
    assert len(sent) == 1


def test_legacy_db_schema_migrates_idempotently(tmp_path: Path):
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """CREATE TABLE canary_guards (
               canary_id TEXT PRIMARY KEY, profile TEXT NOT NULL, state TEXT NOT NULL,
               max_jobs INTEGER NOT NULL DEFAULT 1, claimed_count INTEGER NOT NULL DEFAULT 0,
               claimed_job_key TEXT NOT NULL DEFAULT '', armed_by TEXT NOT NULL DEFAULT 'owner',
               note TEXT NOT NULL DEFAULT '', armed_at TEXT NOT NULL, updated_at TEXT NOT NULL,
               closed_at TEXT NOT NULL DEFAULT ''
           )"""
    )
    conn.execute(
        """CREATE TABLE muse_dispatch_log (
               job_key TEXT PRIMARY KEY, profile TEXT NOT NULL, status TEXT NOT NULL,
               character_ref TEXT NOT NULL DEFAULT '', files_count INTEGER NOT NULL DEFAULT 0,
               result_summary TEXT NOT NULL DEFAULT '', correlation_id TEXT NOT NULL DEFAULT '',
               output_path TEXT NOT NULL DEFAULT '', qa_status TEXT NOT NULL DEFAULT '',
               qa_notes TEXT NOT NULL DEFAULT '', dispatched_at TEXT NOT NULL, updated_at TEXT NOT NULL
           )"""
    )
    conn.commit()
    conn.close()

    # Re-initializing twice must remain idempotent and preserve new columns
    cg = CanaryGuard(db)
    cg2 = CanaryGuard(db)
    adapter = MuseDispatchAdapter(db_path=db, chat_lookup_fn=lambda _p: None, muse_send_fn=lambda *_a, **_k: (False, ""))
    adapter2 = MuseDispatchAdapter(db_path=db, chat_lookup_fn=lambda _p: None, muse_send_fn=lambda *_a, **_k: (False, ""))
    c = sqlite3.connect(str(db))
    cg_cols = {r[1] for r in c.execute("PRAGMA table_info(canary_guards)").fetchall()}
    md_cols = {r[1] for r in c.execute("PRAGMA table_info(muse_dispatch_log)").fetchall()}
    c.close()
    assert "failure_reason" in cg_cols
    assert {"failure_reason", "parent_job_key"}.issubset(md_cols)
    assert cg2.get("missing") is None
    assert adapter2.get_record("missing") is None


def test_media_unavailable_state_persists_across_restart_logic(tmp_path: Path):
    state_file = tmp_path / "state.json"
    state = {"media_unavailable": {"Lieu Nhu Yen": {"01a2a209-ddd6-788d-8fcb-f4a80fe73ba0": {"state": "media_unavailable", "draft": True}}}}
    state_file.write_text(json.dumps(state), encoding="utf-8")
    loaded = json.loads(state_file.read_text(encoding="utf-8"))
    st_unavail = (loaded.get("media_unavailable") or {}).get("Lieu Nhu Yen", {})
    assert "01a2a209-ddd6-788d-8fcb-f4a80fe73ba0" in st_unavail
    assert st_unavail["01a2a209-ddd6-788d-8fcb-f4a80fe73ba0"]["draft"] is True
