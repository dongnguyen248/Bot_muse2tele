# -*- coding: utf-8 -*-
import concurrent.futures
import sys
import time
import types
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from social_manager.content_strategy import (
    ContentStrategyScheduler,
    rotation_category,
)
from social_manager.content_strategy_telegram import (
    STRATEGY_COMMANDS,
    register_strategy_handlers,
)


def _pr2_cfg(**overrides):
    cfg = {
        "enabled": True,
        "max_concurrent_jobs": 1,
        "stale_running_seconds": 60,
        "max_attempts": 3,
        "retry_backoff_seconds": 10,
        "max_qa_attempts": 2,
        "rotation_start_date": "2026-12-23",
        "rotation": ["life_philosophy", "fitness"],
        "daily_window_hours": [6, 22],
        "platforms": ["fanpage", "tiktok", "youtube"],
    }
    cfg.update(overrides)
    return cfg


def test_1_2_3_one_per_day_alternating_rotation_restart_safe(tmp_path):
    db = tmp_path / "pr2.db"
    cfg = _pr2_cfg()
    sched = ContentStrategyScheduler(db_path=db, config=cfg)

    # Day 1 (2026-12-23): Life Philosophy (EXACTLY 1 video)
    j1 = sched.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 8, 0))
    assert j1 is not None and j1["category"] == "life_philosophy"
    # Second call on same day returns None (never 2 videos/day)
    assert sched.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 12, 0)) is None

    # Simulate restart with brand new scheduler instance
    sched2 = ContentStrategyScheduler(db_path=db, config=cfg)
    assert sched2.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 15, 0)) is None

    # Day 2 (2026-12-24): Fitness
    j2 = sched2.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 24, 8, 0))
    assert j2 is not None and j2["category"] == "fitness"

    # Day 3..6 strictly alternate regardless of timezone input (UTC -> VN)
    assert rotation_category("2026-12-25", "2026-12-23") == "life_philosophy"
    assert rotation_category("2026-12-26", "2026-12-23") == "fitness"
    j3 = sched2.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 24, 23, 30, tzinfo=timezone.utc))
    assert j3 is not None and j3["day"] == "2026-12-25" and j3["category"] == "life_philosophy"


def test_4_same_fixed_character_reused_by_both_categories(tmp_path):
    char_block = "NHÂN VẬT CỐ ĐỊNH: Nữ 24 tuổi, tóc đuôi ngựa, giọng ấm áp."
    sched = ContentStrategyScheduler(db_path=tmp_path / "pr2.db", config=_pr2_cfg())
    j1 = sched.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 8, 0), character_block=char_block, character_ref="char_01.jpg")
    j2 = sched.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 24, 8, 0), character_block=char_block, character_ref="char_01.jpg")
    assert j1["category"] == "life_philosophy" and j2["category"] == "fitness"
    assert char_block in j1["prompt"] and char_block in j2["prompt"]
    assert j1["character_ref"] == j2["character_ref"] == "char_01.jpg"


def test_5_generation_failure_bounded_retry_with_backoff(tmp_path):
    sched = ContentStrategyScheduler(db_path=tmp_path / "pr2.db", config=_pr2_cfg(max_attempts=3, retry_backoff_seconds=60))
    j = sched.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 8, 0))

    r1 = sched.dispatch_next(lambda x: False, now_ts=1000.0)
    assert r1["status"] == "pending" and r1["attempts"] == 1 and r1["next_retry_at"] == 1060.0
    # Before backoff elapses, must NOT retry
    assert sched.dispatch_next(lambda x: False, now_ts=1030.0) is None
    # After backoff, retries attempt 2 and 3 then marks failed
    r2 = sched.dispatch_next(lambda x: False, now_ts=1061.0)
    assert r2["status"] == "pending" and r2["attempts"] == 2
    r3 = sched.dispatch_next(lambda x: False, now_ts=1200.0)
    assert r3["status"] == "failed" and r3["attempts"] == 3
    assert sched.dispatch_next(lambda x: True, now_ts=2000.0) is None


def test_6_7_timeout_becomes_uncertain_never_blindly_retried(tmp_path):
    sched = ContentStrategyScheduler(db_path=tmp_path / "pr2.db", config=_pr2_cfg())
    j = sched.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 8, 0))

    res = sched.dispatch_next(lambda x: (_ for _ in ()).throw(TimeoutError("muse timeout")))
    assert res["status"] == "uncertain"
    assert sched.dispatch_next(lambda x: True) is None
    assert sched.retry_failed_generation(j["id"]) is None  # cannot use retry_failed on uncertain


def test_8_qa_failure_blocks_publishing_and_bounds_regen(tmp_path):
    sched = ContentStrategyScheduler(db_path=tmp_path / "pr2.db", config=_pr2_cfg(max_qa_attempts=2))
    j = sched.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 8, 0))

    # First QA fails -> back to pending (same daily job, no duplicate!)
    q1 = sched.record_generation_result(j["id"], video_path="/tmp/bad1.mp4", qa_fn=lambda p: (False, "no audio"))
    assert q1["status"] == "pending" and q1["qa_status"] == "failed" and q1["qa_attempts"] == 1
    assert sched.publish_job(j["id"], lambda job, plat: {"ok": True}).get("publish_blocked") == "qa_or_generation_not_passed"

    # Second QA fails -> permanently failed for the day
    q2 = sched.record_generation_result(j["id"], video_path="/tmp/bad2.mp4", qa_fn=lambda p: (False, "black frames"))
    assert q2["status"] == "failed" and q2["qa_attempts"] == 2
    assert len(sched.list_jobs()) == 1
    assert sched.publish_job(j["id"], lambda job, plat: {"ok": True}).get("publish_blocked") == "qa_or_generation_not_passed"


def test_9_10_publish_failure_retries_same_video_and_prevents_duplicates(tmp_path):
    sched = ContentStrategyScheduler(db_path=tmp_path / "pr2.db", config=_pr2_cfg())
    j = sched.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 8, 0))
    sched.record_generation_result(j["id"], video_path="/tmp/good.mp4", session_id="sess_42", qa_fn=lambda p: (True, "ok"))

    calls = []
    def fake_pub_first(job, plat):
        calls.append((job["video_path"], job["publish_key"], plat))
        if plat == "youtube":
            return {"ok": False, "error": "temporary upload error"}
        return {"ok": True, "id": f"{plat}_1", "url": f"https://{plat}/1"}

    r1 = sched.publish_job(j["id"], fake_pub_first)
    assert r1["status"] == "completed"  # generation state untouched!
    assert r1["publish_status"] == "publish_failed"
    assert r1["platform_results"]["fanpage"]["status"] == "published"
    assert r1["platform_results"]["tiktok"]["status"] == "published"
    assert r1["platform_results"]["youtube"]["status"] == "publish_failed"

    # Retry publishing -> ONLY retries youtube with SAME video_path and publish_key!
    calls.clear()
    r2 = sched.publish_job(j["id"], lambda job, plat: (calls.append((job["video_path"], plat)), {"ok": True, "url": "https://yt/1"})[1])
    assert calls == [("/tmp/good.mp4", "youtube")]
    assert r2["publish_status"] == "published"
    # Calling again is blocked (no duplicate publication!)
    assert sched.publish_job(j["id"], lambda job, plat: {"ok": True}).get("publish_blocked") == "already_published"


def test_11_multi_worker_cannot_double_dispatch(tmp_path):
    db = tmp_path / "pr2.db"
    cfg = _pr2_cfg()
    ContentStrategyScheduler(db_path=db, config=cfg).enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 8, 0))

    def worker(i):
        return ContentStrategyScheduler(db_path=db, config=cfg).dispatch_next(
            lambda j: (time.sleep(0.05), True)[1], worker_id=f"w{i}"
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        claimed = [r for r in ex.map(worker, range(4)) if r is not None]
    assert len(claimed) == 1


def test_12_13_disabled_default_and_telegram_admin_controls(tmp_path):
    sched = ContentStrategyScheduler(db_path=tmp_path / "pr2.db", config=_pr2_cfg(enabled=False))
    assert sched.enqueue_rotating_daily_job("Lieu Nhu Yen") is None

    class FakeBot:
        def __init__(self):
            self.cmds = {}
            self.replies = []
        def message_handler(self, commands=None, **kw):
            def dec(fn):
                for c in (commands or []):
                    self.cmds[c] = fn
                return fn
            return dec
        def reply_to(self, m, txt, **kw):
            self.replies.append(txt)

    fbot = FakeBot()
    register_strategy_handlers(fbot, sched, "Lieu Nhu Yen", lambda u: getattr(u, "id", 0) == 999)
    assert {c for c, _ in STRATEGY_COMMANDS}.issubset(set(fbot.cmds))

    # Unauthorized blocked
    fbot.cmds["strategy_enable"](types.SimpleNamespace(from_user=types.SimpleNamespace(id=111), text="/strategy_enable"))
    assert sched.get_config()["enabled"] is False

    # Authorized enable + disable works
    fbot.cmds["strategy_enable"](types.SimpleNamespace(from_user=types.SimpleNamespace(id=999), text="/strategy_enable"))
    assert sched.get_config()["enabled"] is True
    fbot.cmds["strategy_disable"](types.SimpleNamespace(from_user=types.SimpleNamespace(id=999), text="/strategy_disable"))
    assert sched.get_config()["enabled"] is False


def test_pr1_to_pr2_db_upgrade_idempotent(tmp_path):
    import sqlite3
    db = tmp_path / "pr1_upgrade.db"
    c = sqlite3.connect(str(db))
    c.execute("PRAGMA journal_mode=WAL;")
    c.execute(
        """CREATE TABLE content_strategy_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_key TEXT NOT NULL UNIQUE,
            profile TEXT NOT NULL,
            category TEXT NOT NULL,
            topic_label TEXT NOT NULL,
            day TEXT NOT NULL,
            slot INTEGER NOT NULL,
            theme TEXT NOT NULL,
            prompt TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            last_error TEXT NOT NULL DEFAULT '',
            started_at REAL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )"""
    )
    c.execute(
        """INSERT INTO content_strategy_jobs(
            job_key, profile, category, topic_label, day, slot, theme, prompt, status, created_at, updated_at
        ) VALUES('Lieu Nhu Yen:fitness:2026-12-22:1', 'Lieu Nhu Yen', 'fitness', 'Daily Home Fit',
                 '2026-12-22', 1, 'Old theme', 'Old prompt', 'dispatched',
                 '2026-12-22T08:00:00', '2026-12-22T08:00:00')"""
    )
    c.commit()
    c.close()

    ContentStrategyScheduler(db_path=db, config=_pr2_cfg(enabled=False))
    sched2 = ContentStrategyScheduler(db_path=db, config=_pr2_cfg(enabled=False))
    jobs = sched2.list_jobs()
    assert len(jobs) == 1
    assert jobs[0]["theme"] == "Old theme"
    assert jobs[0]["publish_status"] == "not_started"
    assert jobs[0]["qa_status"] == "not_started"


def test_publish_job_blocks_concurrent_publishing_and_failed_replacement(tmp_path):
    sched = ContentStrategyScheduler(db_path=tmp_path / "pr2.db", config=_pr2_cfg())
    j = sched.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 8, 0))
    sched.record_generation_result(j["id"], video_path="/tmp/good1.mp4", qa_fn=lambda p: (True, "ok"))

    # Simulate replacement failing QA -> clears video_path so old video cannot leak to publish
    q_fail = sched.record_generation_result(j["id"], video_path="/tmp/bad2.mp4", qa_fn=lambda p: (False, "blurry"))
    assert q_fail["video_path"] == "" and q_fail["qa_status"] == "failed"
    assert sched.publish_job(j["id"], lambda job, plat: {"ok": True}).get("publish_blocked") == "qa_or_generation_not_passed"

    # Simulate concurrent publish already in progress
    sched.record_generation_result(j["id"], video_path="/tmp/good2.mp4", qa_fn=lambda p: (True, "ok"))
    with sched._immediate_tx() as conn:
        conn.execute("UPDATE content_strategy_jobs SET publish_status='publishing' WHERE id=?", (j["id"],))
    assert sched.publish_job(j["id"], lambda job, plat: {"ok": True}).get("publish_blocked") == "already_publishing"
