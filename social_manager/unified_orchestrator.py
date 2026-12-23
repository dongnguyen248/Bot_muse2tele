# -*- coding: utf-8 -*-
"""
PR6 — Unified AI Channel Manager Orchestrator.

Single central coordinator unifying:
- PR1/PR2 `ContentStrategyScheduler`
- PR6 `SourceManager` (`/nguon` deduplication + usage tracking)
- PR6 `PublishingManager` (reusing existing FoxProfile adapters)
- PR3 `AnalyticsService`
- Existing `SocialOrchestrator`

Safety:
- Persistent `orchestrator_owner` setting defaults to `"legacy"`, ensuring the old
  and new schedulers NEVER run concurrently.
- All production feature flags remain `False` by default.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import json
import sqlite3
from typing import Any, Callable

from .analytics import AnalyticsService
from .content_strategy import ContentStrategyScheduler
from .orchestrator import SocialOrchestrator
from .publishing_manager import PublishingManager
from .source_manager import SourceManager

OWNERSHIP_KEY = "orchestrator_owner"


def read_orchestrator_owner(db_path: Path | str) -> str:
    """
    Read-only authoritative ownership check used by BOTH the legacy scheduler and
    UnifiedChannelManager (H1).
    - Missing DB file -> `"legacy"` (preserves existing installs before migration).
    - Missing `orchestrator_owner` key -> `"legacy"`.
    - Corrupt/unreadable DB or invalid value -> `"error"` (FAIL CLOSED — neither scheduler runs).
    """
    p = Path(db_path)
    if not p.is_file():
        return "legacy"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(p), timeout=10.0)
        conn.execute("PRAGMA busy_timeout=15000;")
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'"
        ).fetchone()
        if not has_tbl:
            return "legacy"
        row = conn.execute("SELECT value FROM settings WHERE key=?", (OWNERSHIP_KEY,)).fetchone()
        if not row:
            return "legacy"
        val = json.loads(row[0])
        val_s = str(val or "").strip().lower()
        return val_s if val_s in ("legacy", "channel_manager") else "error"
    except Exception:
        return "error"
    finally:
        if conn is not None:
            conn.close()


class UnifiedChannelManager:
    """Single central orchestrator tying together strategy, sources, QA, publishing, and analytics."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        social_data_dir: Path | str | None = None,
        strategy_config: dict[str, Any] | None = None,
    ) -> None:
        self.social = SocialOrchestrator(db_path=db_path, social_data_dir=social_data_dir)
        self.strategy = ContentStrategyScheduler(db_path=db_path, config=strategy_config)
        self.sources = SourceManager(db_path=db_path)
        self.publisher = PublishingManager(db_path=db_path)
        self.analytics = AnalyticsService(db_path=db_path, social_data_dir=social_data_dir)

    def get_owner(self) -> str:
        return read_orchestrator_owner(self.social.store.db_path)

    def set_owner(self, owner: str, actor: str = "admin", *, allow_with_active: bool = False) -> str:
        """
        Atomic ownership transfer (BEGIN IMMEDIATE) checking active publishing/running jobs (H1).
        Refuses transfer while a `publishing` job is active unless `allow_with_active=True`.
        """
        val = (owner or "").strip().lower()
        if val not in ("legacy", "channel_manager"):
            raise ValueError("owner must be 'legacy' or 'channel_manager'")
        ts = datetime.now().isoformat(timespec="seconds")
        with self.social.store._immediate_tx() as conn:
            if not allow_with_active:
                has_pub = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='publishing_jobs'"
                ).fetchone()
                if has_pub:
                    active_pub = conn.execute(
                        "SELECT COUNT(*) FROM publishing_jobs WHERE status='publishing'"
                    ).fetchone()[0]
                    if active_pub > 0:
                        raise ValueError(f"active_publishing_jobs_present:{active_pub}")
                if val == "channel_manager":
                    has_cs = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_strategy_jobs'"
                    ).fetchone()
                    if has_cs:
                        active_gen = conn.execute(
                            "SELECT COUNT(*) FROM content_strategy_jobs WHERE status='running'"
                        ).fetchone()[0]
                        if active_gen > 0:
                            raise ValueError(f"active_generation_jobs_present:{active_gen}")
            conn.execute(
                """INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (OWNERSHIP_KEY, json.dumps(val), ts),
            )
            conn.execute(
                "INSERT INTO audit_log(at, actor, account_id, action, detail) VALUES(?, ?, '', 'set_orchestrator_owner', ?)",
                (ts, actor, json.dumps({"owner": val, "allow_with_active": allow_with_active})),
            )
        return val

    def run_daily_cycle(
        self,
        profile: str,
        *,
        now: datetime | None = None,
        character_block: str = "",
        character_ref: str = "",
        dispatch_fn: Callable[[dict[str, Any]], bool] | None = None,
        qa_fn: Callable[[str], tuple[bool, str]] | None = None,
        video_path: str = "",
        publish_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
        platforms: list[str] | None = None,
    ) -> dict[str, Any]:
        """
        Executes the unified daily workflow ONLY when `orchestrator_owner == 'channel_manager'`.
        Prevents duplicate scheduling alongside legacy auto_post/reference_sources loops.
        """
        if self.get_owner() != "channel_manager":
            return {"status": "blocked_legacy_owner", "ran": False}

        job = self.strategy.enqueue_rotating_daily_job(
            profile,
            now=now,
            character_block=character_block,
            character_ref=character_ref,
        ) or self.strategy.get_today_job(profile, now=now)
        if not job:
            return {"status": "no_job_scheduled_or_disabled", "ran": False}

        # Select least-used active reference source & record usage idempotently
        src = self.sources.pick_next_source()
        if src:
            self.sources.record_usage(src["id"], job["job_key"], generated_content_id=job["job_key"])

        if dispatch_fn is not None and job["status"] == "pending":
            job = self.strategy.dispatch_next(dispatch_fn) or job

        if video_path and job["status"] in ("dispatched", "running", "pending"):
            job = self.strategy.record_generation_result(job["id"], video_path=video_path, qa_fn=qa_fn) or job

        pub_results: dict[str, dict[str, Any]] = {}
        if publish_fn is not None and job["status"] == "completed" and job["qa_status"] == "passed":
            targets = platforms or ["fanpage", "tiktok", "youtube"]
            pub_results = self.publisher.publish_content(
                job["job_key"],
                targets,
                publish_fn,
                profile=profile,
                video_path=job["video_path"],
            )

        return {
            "status": "ok",
            "ran": True,
            "job": job,
            "source_used": src,
            "publish_results": pub_results,
        }

    def dashboard_summary(self, profile: str = "") -> dict[str, Any]:
        return {
            "orchestrator_owner": self.get_owner(),
            "strategy_enabled": bool(self.strategy.get_config().get("enabled")),
            "today_job": self.strategy.get_today_job(profile) if profile else None,
            "source_stats": self.sources.stats(),
            "latest_daily_report": self.analytics.store.get_latest_daily_report(),
            "pending_ai_actions": len(self.analytics.store.list_actions(status="planned", limit=100)),
        }
