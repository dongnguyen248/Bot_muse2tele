# -*- coding: utf-8 -*-
"""Stage D.7-R1 tests — CanaryGuard, durable Muse lifecycle, and publishing integration."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from social_manager.canary_guard import CanaryGuard
from social_manager.muse_dispatch import MuseDispatchAdapter
from social_manager.publishing_manager import FoxProfilePublishingCallback, FoxProfileSubprocessExecutor
from social_manager.unified_orchestrator import StageDOrchestratorLoop, UnifiedChannelManager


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
            "life_philosophy": {"enabled": True, "topic_label": "Life Philosophy", "seed_themes": ["Quiet discipline"]},
            "fitness": {"enabled": True, "topic_label": "Daily Home Fit", "seed_themes": ["Wall push-up"]},
        },
    }


def _make_fake_video(tmp_path: Path, name: str = "canary.mp4", size: int = 2048) -> Path:
    p = tmp_path / name
    p.write_bytes(b"0" * size)
    return p


def test_canary_normal_one_job_and_terminal_lock(tmp_path: Path):
    db = tmp_path / "d7_normal.db"
    cg = CanaryGuard(db)
    cg.arm("c1", "Lieu Nhu Yen", max_jobs=1, armed_by="owner")

    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path, strategy_config=_strategy_cfg())
    um.set_owner("channel_manager", actor="owner")
    sent = []
    adapter = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": f"{p}:1", "profile": p},
        muse_send_fn=lambda c, p, *, seen, files=None: (sent.append(p), (True, "accepted"))[1],
    )
    pub_calls = []

    def fake_pub(job):
        pub_calls.append(job["platform"])
        return {"ok": True, "status": "published", "url": f"https://example.com/{job['platform']}/1"}

    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True},
        dispatch_fn=adapter,
        publish_fn=fake_pub,
        canary_guard=cg,
        canary_id="c1",
    )

    t1 = datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc)
    res1 = loop.tick(now=t1)
    assert res1["ran"] is True
    assert len(sent) == 1
    job = res1["cycle"]["job"]
    assert adapter.get_record(job["job_key"])["status"] == "submitted"
    assert adapter.mark_generating(job["job_key"], note="rendering")["status"] == "generating"

    vid = _make_fake_video(tmp_path)
    out = loop.complete_and_publish(job["id"], str(vid), qa_fn=lambda _p: (True, "ok"))
    assert out["status"] == "completed"
    assert adapter.get_record(job["job_key"])["status"] == "completed"
    assert sorted(pub_calls) == ["fanpage", "tiktok", "youtube"]
    assert cg.get("c1")["state"] == "completed"

    # Repeated ticks on same day or next day are permanently blocked
    assert loop.tick(now=t1)["status"] == "canary_locked_completed"
    t2 = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
    assert loop.tick(now=t2)["status"] == "canary_locked_completed"
    assert len(sent) == 1


def test_canary_concurrent_claims_and_multiple_processes(tmp_path: Path):
    db = tmp_path / "d7_conc.db"
    cg = CanaryGuard(db)
    cg.arm("c_conc", "Lieu Nhu Yen")

    # Multi-thread race with distinct job keys -> strictly 1 winner
    results = []
    barrier = threading.Barrier(6)

    def worker(idx: int):
        barrier.wait()
        r = cg.try_claim("c_conc", f"job_{idx}")
        results.append(r["allowed"])

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1

    # Multi-process race on a fresh canary ID -> strictly 1 winner across OS processes
    cg.arm("c_proc", "OtherProfile")
    code = (
        "import sys; sys.path.insert(0, %r); "
        "from social_manager.canary_guard import CanaryGuard; "
        "g = CanaryGuard(%r); "
        "print('WIN' if g.try_claim('c_proc', sys.argv[1])['allowed'] else 'LOSE')"
    ) % (str(Path(__file__).resolve().parent.parent.parent), str(db))
    procs = [subprocess.Popen([sys.executable, "-c", code, f"pk_{i}"], stdout=subprocess.PIPE, text=True) for i in range(4)]
    outs = [p.communicate(timeout=15)[0].strip() for p in procs]
    assert outs.count("WIN") == 1


def test_canary_restart_same_job_idempotent_and_multi_instance(tmp_path: Path):
    db = tmp_path / "d7_restart.db"
    cg1 = CanaryGuard(db)
    cg1.arm("c_rst", "Lieu Nhu Yen")
    assert cg1.try_claim("c_rst", "job_A")["allowed"] is True

    # Simulated restart: new instance re-claims same job_key -> allowed, count stays 1
    cg2 = CanaryGuard(db)
    res_same = cg2.try_claim("c_rst", "job_A")
    assert res_same["allowed"] is True
    assert res_same["already_claimed"] is True
    assert cg2.get("c_rst")["claimed_count"] == 1

    # Different job_key -> blocked
    assert cg2.try_claim("c_rst", "job_B")["allowed"] is False

    # Cannot arm overlapping active canary
    with pytest.raises(ValueError):
        cg2.arm("c_rst_2", "Lieu Nhu Yen")

    # Disarm locks forever until new ID is armed
    assert cg2.disarm("c_rst", disarmed_by="owner")["state"] == "disarmed"
    assert cg2.try_claim("c_rst", "job_A")["allowed"] is False
    cg2.arm("c_rst_2", "Lieu Nhu Yen")
    assert cg2.get("c_rst_2")["state"] == "armed"


def test_canary_generation_failure_and_uncertain_reconcile(tmp_path: Path):
    db = tmp_path / "d7_fail.db"
    cg = CanaryGuard(db)
    cg.arm("c_fail", "Lieu Nhu Yen")
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path, strategy_config=_strategy_cfg())
    um.set_owner("channel_manager", actor="owner")

    adapter_fail = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": p},
        muse_send_fn=lambda *_a, **_k: (False, "quota_exceeded"),
    )
    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True},
        dispatch_fn=adapter_fail,
        canary_guard=cg,
        canary_id="c_fail",
    )
    res = loop.tick(now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))
    assert res["cycle"]["job"]["status"] == "failed"
    assert cg.get("c_fail")["state"] == "failed"

    # Uncertain dispatch + explicit reconcile
    cg.arm("c_unc", "Prof2")
    adapter_unc = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": p},
        muse_send_fn=lambda *_a, **_k: (_ for _ in ()).throw(TimeoutError("network_drop")),
    )
    with pytest.raises(TimeoutError):
        adapter_unc({"job_key": "k_unc", "profile": "Prof2", "prompt": "go"})
    assert adapter_unc.get_record("k_unc")["status"] == "uncertain"
    assert adapter_unc({"job_key": "k_unc", "profile": "Prof2", "prompt": "go"}) is False
    rec = adapter_unc.reconcile_dispatch("k_unc", "failed", note="verified absent in Muse chat")
    assert rec["status"] == "failed"


def test_canary_partial_publish_failure_preserves_successes(tmp_path: Path):
    db = tmp_path / "d7_partial.db"
    cg = CanaryGuard(db)
    cg.arm("c_part", "Lieu Nhu Yen")
    um = UnifiedChannelManager(db_path=db, social_data_dir=tmp_path, strategy_config=_strategy_cfg())
    um.set_owner("channel_manager", actor="owner")
    adapter = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"key": p},
        muse_send_fn=lambda *_a, **_k: (True, "ok"),
    )

    calls = []

    def partial_pub(job):
        calls.append(job["platform"])
        if job["platform"] == "fanpage":
            return {"ok": False, "status": "failed", "error": "pre_submit_exit_3"}
        return {"ok": True, "status": "published", "url": f"https://ok/{job['platform']}"}

    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True},
        dispatch_fn=adapter,
        publish_fn=partial_pub,
        canary_guard=cg,
        canary_id="c_part",
    )
    res = loop.tick(now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))
    job = res["cycle"]["job"]
    vid = _make_fake_video(tmp_path)
    out = loop.complete_and_publish(job["id"], str(vid), qa_fn=lambda _p: (True, "ok"))
    assert out["publish_results"]["fanpage"]["status"] == "failed"
    assert out["publish_results"]["tiktok"]["status"] == "published"
    assert out["publish_results"]["youtube"]["status"] == "published"
    assert cg.get("c_part")["state"] == "failed"

    # Second publish_content call MUST NOT republish tiktok/youtube!
    calls.clear()
    um.publisher.publish_content(job["job_key"], ["fanpage", "tiktok", "youtube"], partial_pub, profile="Lieu Nhu Yen", video_path=str(vid))
    assert calls == []  # failed requires explicit owner retry; published is skipped


def test_foxprofile_publishing_callback_builds_verified_commands(tmp_path: Path):
    pm_path = tmp_path / "post_map.json"
    pm_path.write_text(json.dumps({
        "profiles": {
            "Lieu Nhu Yen": {
                "fanpages": [{"id": "1449298061607830", "name": "Daily Home Fit"}],
                "tiktok": "dong.nguyen648",
                "youtube": "Fitnesstrainer-u9o",
            }
        }
    }), encoding="utf-8")
    seen_cmds = []

    def fake_run(cmd, **_kw):
        seen_cmds.append(cmd)
        return SimpleNamespace(returncode=0, stdout="Done https://youtu.be/ABC12345678", stderr="warning: minor notice")

    exec_ = FoxProfileSubprocessExecutor(social_post_dir=tmp_path, run_fn=fake_run)
    cb = FoxProfilePublishingCallback(executor=exec_, post_map_path=pm_path, plans_dir=tmp_path / "jobs")
    vid = str(_make_fake_video(tmp_path))

    r_fb = cb({"platform": "fanpage", "profile": "Lieu Nhu Yen", "video_path": vid, "content_id": "j1"})
    r_tt = cb({"platform": "tiktok", "profile": "Lieu Nhu Yen", "video_path": vid, "content_id": "j1"})
    r_yt = cb({"platform": "youtube", "profile": "Lieu Nhu Yen", "video_path": vid, "content_id": "j1"})

    assert r_fb["ok"] and r_tt["ok"] and r_yt["ok"]
    assert r_yt["url"] == "https://youtu.be/ABC12345678"
    assert any("fanpage_post.py" in s for s in seen_cmds[0])
    assert any("tiktok_post.py" in s for s in seen_cmds[1])
    assert any("youtube_post.py" in s for s in seen_cmds[2])
