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
from typing import Any, Callable

from .analytics import AnalyticsService
from .content_strategy import ContentStrategyScheduler
from .orchestrator import SocialOrchestrator
from .publishing_manager import PublishingManager
from .source_manager import SourceManager

OWNERSHIP_KEY = "orchestrator_owner"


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
        val = str(self.social.store.get_setting(OWNERSHIP_KEY, "legacy") or "legacy").strip().lower()
        return val if val in ("legacy", "channel_manager") else "legacy"

    def set_owner(self, owner: str, actor: str = "admin") -> str:
        val = (owner or "").strip().lower()
        if val not in ("legacy", "channel_manager"):
            raise ValueError("owner must be 'legacy' or 'channel_manager'")
        self.social.store.set_setting(OWNERSHIP_KEY, val)
        self.social.store.log_audit(actor, "set_orchestrator_owner", detail={"owner": val})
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
