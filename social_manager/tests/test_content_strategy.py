# -*- coding: utf-8 -*-
import concurrent.futures
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

from social_manager.content_strategy import (
    DEFAULT_CATEGORIES,
    ContentStrategyScheduler,
    backup_database,
    load_strategy_config,
)


def _base_cfg(**overrides):
    cfg = {
        "enabled": True,
        "max_concurrent_jobs": 1,
        "stale_running_seconds": 60,
        "max_attempts": 2,
        "categories": {
            "fitness": {
                "enabled": True,
                "topic_label": "Daily Home Fit",
                "per_day": 1,
                "window_hours": [6, 22],
                "seed_themes": DEFAULT_CATEGORIES["fitness"]["seed_themes"],
            },
            "life_philosophy": {
                "enabled": True,
                "topic_label": "Life Philosophy",
                "per_day": 1,
                "window_hours": [7, 22],
                "seed_themes": DEFAULT_CATEGORIES["life_philosophy"]["seed_themes"],
            },
        },
    }
    cfg.update(overrides)
    return cfg


def test_disabled_by_default_preserves_existing_behavior(tmp_path):
    cfg = load_strategy_config(tmp_path / "missing.json")
    assert cfg["enabled"] is False
    sched = ContentStrategyScheduler(db_path=tmp_path / "cs.db", config_path=tmp_path / "missing.json")
    assert sched.enqueue_daily_jobs("Lieu Nhu Yen", now=datetime(2026, 12, 23, 9, 0)) == []
    assert sched.dispatch_next(lambda job: True) is None


def test_timezone_vn_date_boundary_and_independent_categories(tmp_path):
    sched = ContentStrategyScheduler(db_path=tmp_path / "cs.db", config=_base_cfg())

    # 2026-12-22 16:59 UTC == 2026-12-22 23:59 VN (outside 06-22 window -> nothing enqueued)
    assert sched.enqueue_daily_jobs("Lieu Nhu Yen", now=datetime(2026, 12, 22, 16, 59, tzinfo=timezone.utc)) == []

    # 2026-12-22 23:30 UTC == 2026-12-23 06:30 VN (only fitness open)
    j1 = sched.enqueue_daily_jobs("Lieu Nhu Yen", now=datetime(2026, 12, 22, 23, 30, tzinfo=timezone.utc))
    assert len(j1) == 1 and j1[0]["category"] == "fitness" and j1[0]["day"] == "2026-12-23"

    # 2026-12-23 01:00 UTC == 2026-12-23 08:00 VN (fitness deduped, life_philosophy added)
    j2 = sched.enqueue_daily_jobs("Lieu Nhu Yen", now=datetime(2026, 12, 23, 1, 0, tzinfo=timezone.utc))
    assert len(j2) == 1 and j2[0]["category"] == "life_philosophy" and j2[0]["day"] == "2026-12-23"

    # Prompts reflect distinct, safe, quality guardrails
    by_cat = {j["category"]: j["prompt"] for j in sched.list_jobs()}
    assert "NO spot-reduction myths" in by_cat["fitness"]
    assert "evidence-aware" in by_cat["fitness"]
    assert "no generic motivational slogans" in by_cat["life_philosophy"]


def test_theme_diversity_across_consecutive_days(tmp_path):
    sched = ContentStrategyScheduler(db_path=tmp_path / "cs.db", config=_base_cfg())
    themes = []
    for day in range(1, 5):
        jobs = sched.enqueue_daily_jobs("Lieu Nhu Yen", now=datetime(2026, 12, day, 9, 0))
        fit = next(j for j in jobs if j["category"] == "fitness")
        themes.append(fit["theme"])
    assert len(set(themes)) == 4


def test_concurrent_claiming_only_one_worker_dispatches(tmp_path):
    db = tmp_path / "cs.db"
    cfg = _base_cfg()
    cfg["categories"]["life_philosophy"]["enabled"] = False
    sched_init = ContentStrategyScheduler(db_path=db, config=cfg)
    sched_init.enqueue_daily_jobs("Lieu Nhu Yen", now=datetime(2026, 12, 23, 9, 0))

    def worker(idx: int):
        s = ContentStrategyScheduler(db_path=db, config=cfg)
        return s.dispatch_next(lambda j: (time.sleep(0.05), True)[1], worker_id=f"w{idx}")

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        results = list(ex.map(worker, range(4)))
    claimed = [r for r in results if r is not None]
    assert len(claimed) == 1
    assert claimed[0]["status"] == "dispatched"


def test_interrupted_and_exception_become_uncertain_never_blindly_retried(tmp_path):
    db = tmp_path / "cs.db"
    cfg = _base_cfg()
    cfg["categories"]["life_philosophy"]["enabled"] = False
    sched = ContentStrategyScheduler(db_path=db, config=cfg)
    sched.enqueue_daily_jobs("Lieu Nhu Yen", now=datetime(2026, 12, 23, 9, 0))

    # Simulate timeout/exception inside dispatch_fn -> status MUST be 'uncertain'
    def boom(j):
        raise TimeoutError("Muse response timed out after submit")

    res = sched.dispatch_next(boom)
    assert res["status"] == "uncertain"
    assert sched.dispatch_next(lambda j: True) is None  # no blind retry!

    # Explicit operator retry (attempts=1 < max_attempts=2) puts back to pending
    resolved = sched.resolve_uncertain(res["id"], "retry")
    assert resolved["status"] == "pending"

    # Explicit False (cleanly not submitted) retries up to max_attempts then marks failed
    res2 = sched.dispatch_next(lambda j: False)
    assert res2["status"] == "failed" and res2["attempts"] == 2

    # Recover stale 'running' row -> moves to 'uncertain', NOT 'pending'
    sched.enqueue_daily_jobs("Lieu Nhu Yen", now=datetime(2026, 12, 24, 9, 0))
    with sched._immediate_tx() as conn:
        conn.execute(
            "UPDATE content_strategy_jobs SET status='running', attempts=1, started_at=? WHERE day='2026-12-24'",
            (time.time() - 120,),
        )
    assert sched.recover_interrupted() == 1
    row = next(j for j in sched.list_jobs() if j["day"] == "2026-12-24")
    assert row["status"] == "uncertain"


def test_wal_safe_online_backup_preserves_data(tmp_path):
    db = tmp_path / "cs.db"
    bak = tmp_path / "backup" / "cs_bak.db"
    sched = ContentStrategyScheduler(db_path=db, config=_base_cfg())
    sched.enqueue_daily_jobs("Lieu Nhu Yen", now=datetime(2026, 12, 23, 9, 0))

    backup_database(db, bak)
    assert bak.is_file()
    conn = sqlite3.connect(str(bak))
    count = conn.execute("SELECT COUNT(*) FROM content_strategy_jobs").fetchone()[0]
    conn.close()
    assert count == 2
