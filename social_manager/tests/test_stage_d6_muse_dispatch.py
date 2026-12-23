# -*- coding: utf-8 -*-
"""Stage D.6 tests — Real Muse Dispatch Adapter & end-to-end daily loop."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from social_manager.muse_dispatch import MuseDispatchAdapter
from social_manager.unified_orchestrator import StageDOrchestratorLoop, UnifiedChannelManager


def _strategy_cfg():
    return {
        "enabled": True,
        "max_concurrent_jobs": 1,
        "stale_running_seconds": 3600,
        "max_attempts": 2,
        "retry_backoff_seconds": 0,
        "max_qa_attempts": 2,
        "rotation_start_date": "2026-12-23",
        "rotation": ["life_philosophy", "fitness"],
        "daily_window_hours": [0, 24],
        "platforms": ["fanpage", "tiktok", "youtube"],
        "categories": {
            "life_philosophy": {"enabled": True, "topic_label": "Life Philosophy", "seed_themes": ["Quiet discipline"]},
            "fitness": {"enabled": True, "topic_label": "Daily Home Fit", "seed_themes": ["Wall push-up"]},
        },
    }


def test_muse_dispatch_attaches_fixed_character_and_prevents_duplicates(tmp_path: Path):
    db = tmp_path / "d6.db"
    sent_calls = []
    relays = []

    def fake_send(chat, prompt, *, seen, files=None):
        sent_calls.append({"chat": chat, "prompt": prompt, "files": files})
        seen.add("m1")
        return True, "sent_ok"

    adapter = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": f"{p}:1", "profile": p, "tg": 123},
        muse_send_fn=fake_send,
        character_fn=lambda _p: {"description": "Fixed Creator"},
        character_files_fn=lambda _p: ["/refs/face1.jpg", "/refs/face2.jpg"],
        relay_fn=lambda chat, seen: relays.append((chat["key"], set(seen))),
    )
    job = {"job_key": "Lieu Nhu Yen:daily:2026-12-23", "profile": "Lieu Nhu Yen", "prompt": "Make video"}
    assert adapter(job) is True
    assert len(sent_calls) == 1
    assert sent_calls[0]["files"] == ["/refs/face1.jpg", "/refs/face2.jpg"]
    assert relays == [("Lieu Nhu Yen:1", {"m1"})]
    assert adapter.get_record(job["job_key"])["status"] == "dispatched"

    # Simulated restart with fresh adapter instance -> MUST NOT send again
    adapter2 = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": f"{p}:1", "profile": p, "tg": 123},
        muse_send_fn=fake_send,
    )
    assert adapter2(job) is False
    assert len(sent_calls) == 1


def test_muse_dispatch_failed_uncertain_and_missing_chat(tmp_path: Path):
    db = tmp_path / "d6_err.db"

    # Missing chat -> False, never calls send
    called = []
    a_miss = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda _p: None,
        muse_send_fn=lambda *_a, **_k: (called.append(1), (True, ""))[1],
    )
    assert a_miss({"job_key": "k0", "profile": "P", "prompt": "hi"}) is False
    assert called == []

    # Confirmed ok=False -> failed
    a_fail = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": p},
        muse_send_fn=lambda *_a, **_k: (False, "muse_rejected"),
    )
    assert a_fail({"job_key": "k1", "profile": "P", "prompt": "hi"}) is False
    assert a_fail.get_record("k1")["status"] == "failed"

    # Exception -> uncertain & re-raised (never blindly retried)
    a_unc = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": p},
        muse_send_fn=lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError("dropped")),
    )
    with pytest.raises(TimeoutError):
        a_unc({"job_key": "k2", "profile": "P", "prompt": "hi"})
    assert a_unc.get_record("k2")["status"] == "uncertain"
    assert a_unc({"job_key": "k2", "profile": "P", "prompt": "hi"}) is False


def test_stage_d6_end_to_end_orchestrator_loop_with_muse_adapter(tmp_path: Path):
    db = tmp_path / "d6_e2e.db"
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path, strategy_config=_strategy_cfg())
    um.set_owner("channel_manager", actor="owner")
    um.sources.add_source("https://www.youtube.com/watch?v=REF12345678", title="Hook ref")

    sent = []
    adapter = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": f"{p}:1", "profile": p},
        muse_send_fn=lambda c, p, *, seen, files=None: (sent.append((c, p, files)), (True, "ok"))[1],
        character_fn=lambda _p: {"description": "Fixed Creator"},
        character_files_fn=lambda _p: ["/refs/char.jpg"],
    )
    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True, "analytics_enabled": True},
        dispatch_fn=adapter,
    )
    res = loop.tick(now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))
    assert res["ran"] is True
    assert res["cycle"]["job"]["status"] == "dispatched"
    assert len(sent) == 1
    assert sent[0][2] == ["/refs/char.jpg"]
