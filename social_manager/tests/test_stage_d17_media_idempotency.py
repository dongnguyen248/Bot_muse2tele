# -*- coding: utf-8 -*-
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from social_manager.content_strategy import ContentStrategyScheduler, build_category_prompt
from social_manager.publishing_manager import PublishingManager

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "social_post"))
import stats_report as sr


def test_same_sha256_same_profile_same_platform_blocked_across_content_ids(tmp_path: Path):
    pm = PublishingManager(db_path=tmp_path / "pub.db")
    vid = tmp_path / "video_a.mp4"
    vid.write_bytes(b"identical-media-bytes-123456")

    r1 = pm.execute_job(
        "review_9:cid1",
        "tiktok",
        lambda _j: {"ok": True, "status": "published"},
        profile="Lieu Nhu Yen",
        video_path=str(vid),
    )
    assert r1["status"] == "published" and r1["skipped"] is False
    assert len(r1["media_sha256"]) == 64

    called = []
    r2 = pm.execute_job(
        "daily:2026-12-24",
        "tiktok",
        lambda _j: (called.append(1), {"ok": True, "status": "published"})[1],
        profile="Lieu Nhu Yen",
        video_path=str(vid),
    )
    assert called == []
    assert r2["skipped"] is True
    assert r2["status"] == "cancelled"
    assert r2["duplicate_of"] == "pub:review_9:cid1:tiktok"


def test_same_sha256_different_platform_allowed(tmp_path: Path):
    pm = PublishingManager(db_path=tmp_path / "pub.db")
    vid = tmp_path / "video_shared.mp4"
    vid.write_bytes(b"shared-media-bytes-across-platforms")

    r_fb = pm.execute_job("c1", "fanpage", lambda _j: {"ok": True, "status": "published"}, profile="P", video_path=str(vid))
    r_tt = pm.execute_job("c1", "tiktok", lambda _j: {"ok": True, "status": "published"}, profile="P", video_path=str(vid))
    r_yt = pm.execute_job("c1", "youtube", lambda _j: {"ok": True, "status": "published"}, profile="P", video_path=str(vid))
    assert r_fb["status"] == "published" and r_tt["status"] == "published" and r_yt["status"] == "published"


def test_same_filename_different_sha256_allowed(tmp_path: Path):
    pm = PublishingManager(db_path=tmp_path / "pub.db")
    d1, d2 = tmp_path / "d1", tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    v1, v2 = d1 / "same-name.mp4", d2 / "same-name.mp4"
    v1.write_bytes(b"version-one-bytes")
    v2.write_bytes(b"version-two-different-bytes")

    r1 = pm.execute_job("c1", "youtube", lambda _j: {"ok": True, "status": "published"}, profile="P", video_path=str(v1))
    r2 = pm.execute_job("c2", "youtube", lambda _j: {"ok": True, "status": "published"}, profile="P", video_path=str(v2))
    assert r1["status"] == "published" and r2["status"] == "published"
    assert r1["media_sha256"] != r2["media_sha256"]


def test_same_sha256_different_filename_blocked(tmp_path: Path):
    pm = PublishingManager(db_path=tmp_path / "pub.db")
    v1, v2 = tmp_path / "first-name.mp4", tmp_path / "renamed-copy.mp4"
    v1.write_bytes(b"exact-same-payload-bytes")
    v2.write_bytes(b"exact-same-payload-bytes")

    r1 = pm.execute_job("c1", "fanpage", lambda _j: {"ok": True, "status": "published"}, profile="P", video_path=str(v1))
    r2 = pm.execute_job("c2", "fanpage", lambda _j: {"ok": True, "status": "published"}, profile="P", video_path=str(v2))
    assert r1["status"] == "published"
    assert r2["skipped"] is True and r2["duplicate_of"] == "pub:c1:fanpage"


def test_uncertain_state_blocks_duplicate_media_claim(tmp_path: Path):
    pm = PublishingManager(db_path=tmp_path / "pub.db")
    vid = tmp_path / "uncertain-vid.mp4"
    vid.write_bytes(b"uncertain-bytes")

    r1 = pm.execute_job(
        "c1",
        "youtube",
        lambda _j: {"ok": False, "status": "uncertain", "error": "timeout"},
        profile="P",
        video_path=str(vid),
    )
    assert r1["status"] == "uncertain"

    called = []
    r2 = pm.execute_job(
        "c2",
        "youtube",
        lambda _j: (called.append(1), {"ok": True, "status": "published"})[1],
        profile="P",
        video_path=str(vid),
    )
    assert called == []
    assert r2["skipped"] is True and r2["duplicate_of"] == "pub:c1:youtube"


def test_concurrent_workers_cannot_claim_same_media_identity(tmp_path: Path):
    pm = PublishingManager(db_path=tmp_path / "pub.db")
    vid = tmp_path / "race-vid.mp4"
    vid.write_bytes(b"concurrent-race-bytes")

    executions = []
    lock = threading.Lock()

    def slow_exec(_job):
        with lock:
            executions.append(1)
        time.sleep(0.05)
        return {"ok": True, "status": "published"}

    def run(idx: int):
        return pm.execute_job(f"race-{idx}", "tiktok", slow_exec, profile="Lieu Nhu Yen", video_path=str(vid))

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(run, range(4)))

    assert len(executions) == 1
    assert sum(1 for r in results if r["status"] == "published" and not r["skipped"]) == 1
    assert sum(1 for r in results if r["skipped"] is True) == 3


def test_legacy_db_without_media_sha256_migrates_cleanly(tmp_path: Path):
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        """CREATE TABLE publishing_jobs (
            publishing_job_id TEXT PRIMARY KEY,
            content_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            profile TEXT NOT NULL DEFAULT '',
            video_path TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            attempt_count INTEGER NOT NULL DEFAULT 0,
            published_url TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            published_at TEXT NOT NULL DEFAULT '',
            UNIQUE(content_id, platform)
        )"""
    )
    conn.execute(
        "INSERT INTO publishing_jobs VALUES('pub:old:tiktok','old','tiktok','P','/v/old.mp4','published',1,'','','2026-12-20','2026-12-20','2026-12-20')"
    )
    conn.commit()
    conn.close()

    pm = PublishingManager(db_path=db)
    jobs = pm.list_jobs()
    assert len(jobs) == 1 and jobs[0]["media_sha256"] == ""


def test_category_alternation_and_platform_prompt_guidance(tmp_path: Path):
    strat = ContentStrategyScheduler(
        db_path=tmp_path / "strat.db",
        config={
            "enabled": True,
            "daily_window_hours": [0, 24],
            "rotation_start_date": "2026-12-23",
            "rotation": ["life_philosophy", "fitness"],
            "categories": {},
        },
    )
    j1 = strat.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 10, 0, tzinfo=timezone.utc))
    j1_dup = strat.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc))
    j2 = strat.enqueue_rotating_daily_job("Lieu Nhu Yen", now=datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc))
    assert j1["category"] == "life_philosophy"
    assert j1_dup is None  # one video per day enforced
    assert j2["category"] == "fitness"

    p_life = build_category_prompt("Lieu Nhu Yen", "life_philosophy", "Quiet habits", "Life Philosophy")
    p_fit = build_category_prompt("Lieu Nhu Yen", "fitness", "Wall push-ups", "Fitness")
    assert "never a filename slug" in p_life.lower()
    assert "no generic motivational quotations" in p_life.lower()
    assert "low-impact, no-equipment" in p_fit.lower()
    assert "no artificial engagement bait" in p_life.lower()


def test_stats_report_excludes_duplicates_from_unique_average_and_keeps_none_as_dash():
    now = datetime(2026, 12, 24, 14, 0)
    notes = []
    pl = {
        "platform": "fanpage",
        "account": "1449298061607830",
        "name": "Daily Home Fit",
        "url": "https://www.facebook.com/1449298061607830",
        "followers": 10,
        "posts": [
            {"id": "1", "title": "Freedom is not found by chance. It is built quietly.", "at": "2026-12-24T09:10", "views": 4, "likes": 1, "comments": 0},
            {"id": "2", "title": "Freedom is not found by chance. It is built quietly.", "at": "2026-12-24T08:53", "views": 3, "likes": 0, "comments": 0},
            {"id": "3", "title": "Glute bridges in 20 seconds — lift and squeeze", "at": "2026-12-22T16:45", "views": 226, "likes": None, "comments": 0},
        ],
    }
    txt, _, meta = sr.platform_block(pl, None, now, notes)
    assert "2 bài duy nhất (+1 trùng)" in txt
    assert meta["posts"] == 2 and meta["duplicates"] == 1
    assert meta["avg"] == 115.0  # (4 + 226) / 2, excluding duplicate id=2 (3 views)
    assert any("🔁" in n for n in notes)


def _create_legacy_db(db_path: Path, rows: list[tuple]) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """CREATE TABLE publishing_jobs (
            publishing_job_id TEXT PRIMARY KEY,
            content_id TEXT NOT NULL,
            platform TEXT NOT NULL,
            profile TEXT NOT NULL DEFAULT '',
            video_path TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            attempt_count INTEGER NOT NULL DEFAULT 0,
            published_url TEXT NOT NULL DEFAULT '',
            error_message TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            published_at TEXT NOT NULL DEFAULT '',
            UNIQUE(content_id, platform)
        )"""
    )
    conn.executemany(
        "INSERT INTO publishing_jobs VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        rows,
    )
    conn.commit()
    conn.close()


def test_legacy_backfill_protects_published_and_uncertain_and_reports_missing(tmp_path: Path):
    db = tmp_path / "legacy_backfill.db"
    vid_pub = tmp_path / "legacy-pub.mp4"
    vid_unc = tmp_path / "legacy-unc.mp4"
    vid_pub.write_bytes(b"legacy-published-payload")
    vid_unc.write_bytes(b"legacy-uncertain-payload")
    missing_path = str(tmp_path / "deleted-old.mp4")

    _create_legacy_db(
        db,
        [
            ("pub:old1:tiktok", "old1", "tiktok", "Lieu Nhu Yen", str(vid_pub), "published", 1, "", "", "2026-12-20", "2026-12-20", "2026-12-20"),
            ("pub:old2:youtube", "old2", "youtube", "Lieu Nhu Yen", str(vid_unc), "uncertain", 1, "", "timeout", "2026-12-21", "2026-12-21", ""),
            ("pub:old3:fanpage", "old3", "fanpage", "Lieu Nhu Yen", missing_path, "published", 1, "", "", "2026-12-19", "2026-12-19", "2026-12-19"),
        ],
    )

    pm = PublishingManager(db_path=db)
    jobs = {j["publishing_job_id"]: j for j in pm.list_jobs()}
    assert len(jobs["pub:old1:tiktok"]["media_sha256"]) == 64
    assert jobs["pub:old1:tiktok"]["status"] == "published"
    assert len(jobs["pub:old2:youtube"]["media_sha256"]) == 64
    assert jobs["pub:old2:youtube"]["status"] == "uncertain"
    assert jobs["pub:old3:fanpage"]["media_sha256"] == ""
    assert jobs["pub:old3:fanpage"]["status"] == "published"

    # Second run is strictly idempotent and reports the 1 unresolved missing file.
    rep = pm.backfill_media_sha256()
    assert rep["scanned"] == 1
    assert rep["backfilled"] == 0
    assert rep["unresolved_count"] == 1
    assert rep["unresolved"][0]["publishing_job_id"] == "pub:old3:fanpage"
    assert rep["skipped_already_hashed"] == 2

    # Different content_id AND different profile casing cannot bypass legacy published/uncertain media!
    called = []
    r_dup_pub = pm.execute_job(
        "new-content-id",
        "tiktok",
        lambda _j: (called.append("tt"), {"ok": True, "status": "published"})[1],
        profile=" lieu nhu yen ",
        video_path=str(vid_pub),
    )
    r_dup_unc = pm.execute_job(
        "new-content-id-2",
        "youtube",
        lambda _j: (called.append("yt"), {"ok": True, "status": "published"})[1],
        profile="Lieu Nhu Yen",
        video_path=str(vid_unc),
    )
    assert called == []
    assert r_dup_pub["skipped"] is True and r_dup_pub["duplicate_of"] == "pub:old1:tiktok"
    assert r_dup_unc["skipped"] is True and r_dup_unc["duplicate_of"] == "pub:old2:youtube"


def test_seed_historical_autopost_events_exact_7_pairs_idempotent(tmp_path: Path):
    import json

    qroot = tmp_path / "social_queue"
    prof_dir = qroot / "Lieu Nhu Yen"
    prof_dir.mkdir(parents=True)
    f_gb = prof_dir / "20-second-glute-bridge-workout.mp4"
    f_lc = prof_dir / "20-second-low-impact-cardio-workout.mp4"
    f_wp = prof_dir / "20-second-wall-push-up-workout.mp4"
    f_zero = prof_dir / "zero-byte-old.mp4"
    f_gb.write_bytes(b"glute-bridge-video-bytes")
    f_lc.write_bytes(b"low-impact-cardio-video-bytes")
    f_wp.write_bytes(b"wall-push-up-video-bytes")
    f_zero.write_bytes(b"")

    events = [
        {"at": "2026-12-22T09:46:00", "profile": "Lieu Nhu Yen", "file": f_gb.name, "target": "fanpage", "result": "done", "detail": "", "platform": "fanpage"},
        {"at": "2026-12-20T09:22:50", "profile": "Lieu Nhu Yen", "file": f_gb.name, "target": "tiktok", "result": "done", "detail": "", "platform": "tiktok"},
        {"at": "2026-12-20T09:25:49", "profile": "Lieu Nhu Yen", "file": f_gb.name, "target": "youtube", "result": "done", "detail": "https://youtu.be/0o3bO9qgZ60", "platform": "youtube"},
        {"at": "2026-12-22T09:49:21", "profile": "Lieu Nhu Yen", "file": f_lc.name, "target": "tiktok", "result": "done", "detail": "", "platform": "tiktok"},
        {"at": "2026-12-22T09:52:21", "profile": "Lieu Nhu Yen", "file": f_lc.name, "target": "youtube", "result": "done", "detail": "https://youtu.be/dJIKgYTZM7Y", "platform": "youtube"},
        {"at": "2026-12-21T09:58:36", "profile": "Lieu Nhu Yen", "file": f_wp.name, "target": "tiktok", "result": "done", "detail": "", "platform": "tiktok"},
        {"at": "2026-12-21T10:01:35", "profile": "Lieu Nhu Yen", "file": f_wp.name, "target": "youtube", "result": "done", "detail": "https://youtu.be/ab4qM-Ojudo", "platform": "youtube"},
        {"at": "2026-12-21T09:56:15", "profile": "Lieu Nhu Yen", "file": f_gb.name, "target": "fb_personal", "result": "done", "detail": "", "platform": "fb_personal"},
        {"at": "2026-12-18T05:00:00", "profile": "Lieu Nhu Yen", "file": f_zero.name, "target": "tiktok", "result": "done", "detail": "", "platform": "tiktok"},
        {"at": "2026-12-18T05:12:21", "profile": "Lieu Nhu Yen", "file": f_gb.name, "target": "fanpage", "result": "retry", "detail": "err", "platform": "fanpage"},
    ]
    ev_path = tmp_path / "auto_post_events.jsonl"
    raw_before = "\n".join(json.dumps(e) for e in events) + "\n"
    ev_path.write_text(raw_before, encoding="utf-8")

    pm = PublishingManager(db_path=tmp_path / "seed.db")
    rep1 = pm.seed_historical_autopost_events(ev_path, qroot)
    assert rep1["imported_count"] == 7
    assert rep1["skipped_count"] == 2
    reasons = {s["reason"] for s in rep1["skipped"]}
    assert reasons == {"unsupported_platform", "zero_byte_file"}
    assert ev_path.read_text(encoding="utf-8") == raw_before

    # Verify timestamps and URLs preserved verbatim (no fabrication).
    jobs = {j["publishing_job_id"]: j for j in pm.list_jobs()}
    assert jobs["pub:legacy_autopost:20-second-glute-bridge-workout:youtube"]["published_url"] == "https://youtu.be/0o3bO9qgZ60"
    assert jobs["pub:legacy_autopost:20-second-glute-bridge-workout:tiktok"]["published_url"] == ""
    assert jobs["pub:legacy_autopost:20-second-glute-bridge-workout:tiktok"]["published_at"] == "2026-12-20T09:22:50"

    # Second run inserts 0 additional records.
    rep2 = pm.seed_historical_autopost_events(ev_path, qroot)
    assert rep2["imported_count"] == 0
    assert rep2["skipped_count"] == 9
    assert len(pm.list_jobs()) == 7

    # Seeded historical media blocks future duplicate publishing under a new content_id.
    called = []
    r_block = pm.execute_job(
        "future-daily-job",
        "tiktok",
        lambda _j: (called.append(1), {"ok": True, "status": "published"})[1],
        profile="Lieu Nhu Yen",
        video_path=str(f_lc),
    )
    assert called == []
    assert r_block["skipped"] is True
    assert r_block["duplicate_of"] == "pub:legacy_autopost:20-second-low-impact-cardio-workout:tiktok"
