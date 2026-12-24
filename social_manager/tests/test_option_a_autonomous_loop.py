# -*- coding: utf-8 -*-
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from social_manager.muse_dispatch import MuseDispatchAdapter
from social_manager.publishing_manager import FoxProfilePublishingCallback
from social_manager.unified_orchestrator import StageDOrchestratorLoop, UnifiedChannelManager


def test_routed_profile_resolution_and_post_json_caption(tmp_path: Path):
    pm_path = tmp_path / "post_map.json"
    pm_path.write_text(
        json.dumps(
            {
                "profiles": {
                    "Lieu Nhu Yen": {
                        "fanpages": [{"id": "1449298061607830", "name": "Daily Home Fit"}],
                        "tiktok": "dong.nguyen648",
                        "youtube": "Fitnesstrainer-u9o",
                    }
                },
                "routes": {
                    "dacdong.na": {
                        "fanpage": ["1449298061607830"],
                        "tiktok": ["dong.nguyen648"],
                        "youtube": ["Fitnesstrainer-u9o"],
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    video = tmp_path / "sample.mp4"
    video.write_bytes(b"\x00" * 1024)
    video.with_suffix(".post.json").write_text(
        json.dumps({"facebook": "Auto FB caption from post.json"}),
        encoding="utf-8",
    )
    captured = {}

    def fake_exec(job, **kwargs):
        captured["profile"] = job["profile"]
        captured["plan_path"] = kwargs.get("plan_path")
        return {"ok": True, "status": "published"}

    cb = FoxProfilePublishingCallback(
        executor=fake_exec,
        post_map_path=pm_path,
        plans_dir=tmp_path / "plans",
    )
    res = cb({"platform": "fanpage", "profile": "dacdong.na", "video_path": str(video), "content_id": "cid1"})
    assert res["ok"] is True
    assert captured["profile"] == "Lieu Nhu Yen"
    plan = json.loads(Path(captured["plan_path"]).read_text(encoding="utf-8"))
    assert plan[0]["video_caption"] == "Auto FB caption from post.json"
    assert "video_at" in plan[0]


def test_routed_callback_forwards_tiktok_and_youtube_post_json_metadata(tmp_path: Path):
    pm_path = tmp_path / "post_map.json"
    pm_path.write_text(
        json.dumps(
            {
                "profiles": {
                    "Lieu Nhu Yen": {
                        "fanpages": [{"id": "1449298061607830", "name": "Daily Home Fit"}],
                        "tiktok": "dong.nguyen648",
                        "youtube": "Fitnesstrainer-u9o",
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    video = tmp_path / "quiet-discipline-builds-lasting-freedom.mp4"
    video.write_bytes(b"\x00" * 1024)
    cover1 = tmp_path / "quiet-discipline-builds-lasting-freedom.cover1.jpg"
    cover2 = tmp_path / "quiet-discipline-builds-lasting-freedom.cover2.jpg"
    cover1.write_bytes(b"img1")
    cover2.write_bytes(b"img2")
    video.with_suffix(".post.json").write_text(
        json.dumps(
            {
                "title": "Quiet Discipline Builds Freedom",
                "description": "Small daily habits compound.\nWhich habit do you protect?",
                "hashtags": ["discipline", "#dailyhabits"],
                "tiktok": "Small daily habits compound.\nWhich one do you protect? #discipline",
                "facebook": "FB caption here",
            }
        ),
        encoding="utf-8",
    )
    calls = {}

    def fake_exec(job, **kwargs):
        calls[job["platform"]] = dict(kwargs)
        return {"ok": True, "status": "published"}

    cb = FoxProfilePublishingCallback(
        executor=fake_exec,
        post_map_path=pm_path,
        plans_dir=tmp_path / "plans",
    )
    r_tt = cb({"platform": "tiktok", "profile": "Lieu Nhu Yen", "video_path": str(video), "content_id": "cid2"})
    r_yt = cb({"platform": "youtube", "profile": "Lieu Nhu Yen", "video_path": str(video), "content_id": "cid2"})
    assert r_tt["ok"] and r_yt["ok"]

    tt_cap = Path(calls["tiktok"]["caption_file"]).read_text(encoding="utf-8")
    assert "\n" not in tt_cap
    assert "Small daily habits compound." in tt_cap
    assert "#discipline" in tt_cap

    assert calls["youtube"]["title"] == "Quiet Discipline Builds Freedom"
    yt_cap = Path(calls["youtube"]["caption_file"]).read_text(encoding="utf-8")
    assert "Which habit do you protect?" in yt_cap
    assert "#discipline #dailyhabits" in yt_cap
    assert calls["youtube"]["thumbs"] == [str(cover1), str(cover2)]


def test_muse_dispatch_uses_profile_picker_fn(tmp_path: Path):
    db = tmp_path / "cm.db"
    sent_to = []

    adapter = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"profile": p, "tg": "-1/424"},
        muse_send_fn=lambda chat, prompt, **kw: (sent_to.append(chat["profile"]) or True, "ok"),
        profile_picker_fn=lambda _job: "dacdong.na",
    )
    ok = adapter({"job_key": "Lieu Nhu Yen:daily:2026-12-25", "profile": "Lieu Nhu Yen", "prompt": "Create 30s video"})
    assert ok is True
    assert sent_to == ["dacdong.na"]
    rec = adapter.get_record("Lieu Nhu Yen:daily:2026-12-25")
    assert rec["profile"] == "dacdong.na"
    assert rec["status"] == "submitted"


def test_stage_d_auto_completes_finished_non_draft_mp4_only(tmp_path: Path):
    db = tmp_path / "cm.db"
    queue_root = tmp_path / "social_queue"
    prof_dir = queue_root / "dacdong.na"
    prof_dir.mkdir(parents=True)

    um = UnifiedChannelManager(
        db_path=db,
        social_data_dir=tmp_path,
        strategy_config={
            "enabled": True,
            "daily_window_hours": [0, 24],
            "rotation_start_date": "2026-12-23",
            "rotation": ["life_philosophy", "fitness"],
            "categories": {},
        },
    )
    um.set_owner("channel_manager", actor="test")

    adapter = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"profile": p, "tg": "-1/424"},
        muse_send_fn=lambda chat, prompt, **kw: (True, "submitted"),
        profile_picker_fn=lambda _job: "dacdong.na",
    )
    published = []

    def fake_pub(job):
        published.append(job["platform"])
        return {"ok": True, "status": "published", "url": f"https://example.com/{job['platform']}"}

    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True, "video_automation_enabled": True, "analytics_enabled": False},
        dispatch_fn=adapter,
        publish_fn=fake_pub,
        video_queue_root=queue_root,
    )
    loop._default_qa = lambda _p: (True, "qa_ok:30.0s")

    now = datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc)
    t1 = loop.tick(now=now)
    assert t1["ran"] is True
    assert published == []

    # Draft video must be ignored
    draft = prof_dir / "topic-draft.mp4"
    draft.write_bytes(b"\x00" * 1_500_000)
    draft.with_suffix(".post.json").write_text("{}", encoding="utf-8")
    later = time.time() + 60
    os.utime(draft, (later, later))
    t2 = loop.tick(now=datetime.fromtimestamp(later + 30, tz=timezone.utc))
    assert "auto_completed" not in t2
    assert published == []

    # Final non-draft video triggers QA + publishing on all 3 platforms
    final_mp4 = prof_dir / "topic-final.mp4"
    final_mp4.write_bytes(b"\x00" * 1_500_000)
    final_mp4.with_suffix(".post.json").write_text(json.dumps({"facebook": "hello"}), encoding="utf-8")
    os.utime(final_mp4, (later + 10, later + 10))
    t3 = loop.tick(now=datetime.fromtimestamp(later + 40, tz=timezone.utc))
    assert t3["auto_completed"]["status"] == "completed"
    assert sorted(published) == ["fanpage", "tiktok", "youtube"]


def test_try_complete_pending_dispatch_skips_already_published_video(tmp_path: Path):
    db = tmp_path / "cm.db"
    queue_root = tmp_path / "social_queue"
    prof_dir = queue_root / "dacdong.na"
    prof_dir.mkdir(parents=True)

    um = UnifiedChannelManager(
        db_path=db,
        social_data_dir=tmp_path,
        strategy_config={
            "enabled": True,
            "daily_window_hours": [0, 24],
            "rotation_start_date": "2026-12-23",
            "rotation": ["life_philosophy", "fitness"],
            "categories": {},
        },
    )
    um.set_owner("channel_manager", actor="test")

    reused = prof_dir / "already-posted-final.mp4"
    reused.write_bytes(b"\x00" * 1_500_000)
    reused.with_suffix(".post.json").write_text(json.dumps({"facebook": "old"}), encoding="utf-8")

    # Pretend this exact file was already published by an earlier job.
    um.publisher.execute_job(
        "old-job-key",
        "tiktok",
        lambda _j: {"ok": True, "status": "published"},
        profile="Lieu Nhu Yen",
        video_path=str(reused),
    )

    adapter = MuseDispatchAdapter(
        db_path=db,
        chat_lookup_fn=lambda p: {"profile": p, "tg": "-1/424"},
        muse_send_fn=lambda chat, prompt, **kw: (True, "submitted"),
        profile_picker_fn=lambda _job: "dacdong.na",
    )
    published = []
    loop = StageDOrchestratorLoop(
        um,
        "Lieu Nhu Yen",
        config={"content_strategy_enabled": True, "video_automation_enabled": True, "analytics_enabled": False},
        dispatch_fn=adapter,
        publish_fn=lambda j: (published.append(j["platform"]), {"ok": True, "status": "published"})[1],
        video_queue_root=queue_root,
    )
    loop._default_qa = lambda _p: (True, "qa_ok:30.0s")

    loop.tick(now=datetime(2026, 12, 25, 9, 0, tzinfo=timezone.utc))
    later = time.time() + 60
    os.utime(reused, (later, later))
    t2 = loop.tick(now=datetime.fromtimestamp(later + 30, tz=timezone.utc))
    assert "auto_completed" not in t2
    assert published == []
