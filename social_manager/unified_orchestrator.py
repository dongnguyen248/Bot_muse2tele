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

import json
import logging
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .analytics import AnalyticsService
from .content_strategy import ContentStrategyScheduler
from .orchestrator import SocialOrchestrator
from .publishing_manager import PublishingManager
from .source_manager import SourceManager

logger = logging.getLogger(__name__)
OWNERSHIP_KEY = "orchestrator_owner"
EPOCH_KEY = "orchestrator_epoch"
ALLOWED_VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".webm"})


def validate_video_qa(
    video_path: str | Path,
    *,
    min_bytes: int = 1024,
    allowed_exts: frozenset[str] = ALLOWED_VIDEO_EXTS,
) -> tuple[bool, str]:
    """Fail-closed pre-publishing video QA gate (Stage D)."""
    raw = str(video_path or "").strip()
    if not raw:
        return False, "qa_missing_path"
    p = Path(raw)
    if not p.is_file():
        return False, f"qa_file_not_found:{p.name}"
    if p.suffix.lower() not in allowed_exts:
        return False, f"qa_unsupported_ext:{p.suffix}"
    try:
        sz = p.stat().st_size
    except OSError as exc:
        return False, f"qa_stat_error:{exc}"
    if sz < min_bytes:
        return False, f"qa_file_too_small:{sz}"
    try:
        with p.open("rb") as fh:
            if not fh.read(min(16, sz)):
                return False, "qa_unreadable"
    except OSError as exc:
        return False, f"qa_read_error:{exc}"
    return True, f"qa_ok:{sz}_bytes"

LEASE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS orchestrator_leases (
    lease_id TEXT PRIMARY KEY,
    owner TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    acquired_at TEXT NOT NULL
);
"""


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
        with self.social.store._immediate_tx() as conn:
            conn.execute(LEASE_SCHEMA_SQL.strip())

    def get_owner(self) -> str:
        return read_orchestrator_owner(self.social.store.db_path)

    def get_epoch(self) -> int:
        val = self.social.store.get_setting(EPOCH_KEY, 0)
        try:
            return int(val or 0)
        except (TypeError, ValueError):
            return 0

    def _check_legacy_files_idle(self) -> str:
        """
        Checks legacy `auto_post_status.json` (`current`) and `net_slot.json` inside
        `self.analytics.social_data_dir`. Fails closed (returns non-empty reason) if active or corrupt.
        """
        data_dir = Path(self.analytics.social_data_dir)
        status_file = data_dir / "auto_post_status.json"
        if status_file.is_file():
            try:
                st = json.loads(status_file.read_text(encoding="utf-8"))
                if not isinstance(st, dict):
                    return "legacy_status_corrupt"
                if str(st.get("current") or "").strip():
                    return f"legacy_active_job:{st.get('current')}"
            except (OSError, ValueError):
                return "legacy_status_unreadable"
        slot_file = data_dir / "net_slot.json"
        if slot_file.is_file():
            try:
                sl = json.loads(slot_file.read_text(encoding="utf-8"))
                who = sl.get("who") if isinstance(sl, dict) else "unknown"
                return f"net_slot_active:{who}"
            except (OSError, ValueError):
                return "net_slot_corrupt"
        return ""

    def set_owner(self, owner: str, actor: str = "admin", *, allow_with_active: bool = False) -> str:
        """
        Atomic fenced ownership transfer (`BEGIN IMMEDIATE`) checking:
        1. Active `orchestrator_leases` rows (acquired atomically by legacy `auto_post.py` before uploads).
        2. Active `publishing_jobs` (`status='publishing'`).
        3. Active `content_strategy_jobs` (`status='running'`) when switching to `channel_manager`.
        4. Legacy `auto_post_status.json` (`current`) and `net_slot.json` (fail-closed if corrupt).
        Increments monotonic `orchestrator_epoch` on every successful transfer.
        """
        val = (owner or "").strip().lower()
        if val not in ("legacy", "channel_manager"):
            raise ValueError("owner must be 'legacy' or 'channel_manager'")
        ts = datetime.now().isoformat(timespec="seconds")
        with self.social.store._immediate_tx() as conn:
            conn.execute(LEASE_SCHEMA_SQL.strip())
            if not allow_with_active:
                active_leases = conn.execute(
                    "SELECT COUNT(*) FROM orchestrator_leases WHERE owner != ?",
                    (val,),
                ).fetchone()[0]
                if active_leases > 0:
                    raise ValueError(f"active_owner_leases_present:{active_leases}")
                legacy_busy = self._check_legacy_files_idle()
                if legacy_busy:
                    raise ValueError(legacy_busy)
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
            ep_row = conn.execute("SELECT value FROM settings WHERE key=?", (EPOCH_KEY,)).fetchone()
            try:
                new_epoch = int(json.loads(ep_row[0]) if ep_row else 0) + 1
            except (TypeError, ValueError):
                new_epoch = 1
            conn.execute(
                """INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (OWNERSHIP_KEY, json.dumps(val), ts),
            )
            conn.execute(
                """INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (EPOCH_KEY, json.dumps(new_epoch), ts),
            )
            conn.execute(
                "INSERT INTO audit_log(at, actor, account_id, action, detail) VALUES(?, ?, '', 'set_orchestrator_owner', ?)",
                (ts, actor, json.dumps({"owner": val, "epoch": new_epoch, "allow_with_active": allow_with_active})),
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

    def rollback_to_legacy(self, actor: str = "owner", *, allow_with_active: bool = False) -> dict[str, Any]:
        """Atomically transfers ownership back to `legacy`, preserving all Stage D history."""
        owner = self.set_owner("legacy", actor=actor, allow_with_active=allow_with_active)
        return {"owner": owner, "epoch": self.get_epoch()}

    def dashboard_summary(self, profile: str = "") -> dict[str, Any]:
        return {
            "orchestrator_owner": self.get_owner(),
            "orchestrator_epoch": self.get_epoch(),
            "strategy_enabled": bool(self.strategy.get_config().get("enabled")),
            "today_job": self.strategy.get_today_job(profile) if profile else None,
            "source_stats": self.sources.stats(),
            "latest_daily_report": self.analytics.store.get_latest_daily_report(),
            "pending_ai_actions": len(self.analytics.store.list_actions(status="planned", limit=100)),
        }


class StageDOrchestratorLoop:
    """
    One-shot, exception-safe background loop for the Unified AI Channel Manager (Stage D).
    - Runs daily cycle ONLY when `orchestrator_owner == 'channel_manager'` AND `content_strategy_enabled`.
    - Ingests analytics JSONL when `analytics_enabled`.
    - Never fabricates videos or posts when `dispatch_fn`/`publish_fn` are not wired.
    """

    def __init__(
        self,
        manager: UnifiedChannelManager,
        profile: str,
        *,
        config: dict[str, Any] | None = None,
        interval_seconds: float = 300.0,
        dispatch_fn: Callable[[dict[str, Any]], bool] | None = None,
        publish_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.manager = manager
        self.profile = profile
        self.config = dict(config or {})
        self.interval_seconds = max(10.0, float(interval_seconds))
        self.dispatch_fn = dispatch_fn
        self.publish_fn = publish_fn
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def tick(self, now: datetime | None = None) -> dict[str, Any]:
        if self.manager.get_owner() != "channel_manager":
            return {"status": "blocked_not_owner", "ran": False}
        out: dict[str, Any] = {"status": "ok", "ran": False}
        if self.config.get("content_strategy_enabled") and self.profile:
            out["cycle"] = self.manager.run_daily_cycle(
                self.profile,
                now=now,
                dispatch_fn=self.dispatch_fn,
                qa_fn=validate_video_qa,
                publish_fn=self.publish_fn,
            )
            out["ran"] = bool(out["cycle"].get("ran"))
        if self.config.get("analytics_enabled"):
            out["analytics"] = self.manager.analytics.ingest_stats_dir()
        return out

    def start(self) -> bool:
        with self._lock:
            if self._started:
                return False
            self._stop_event.clear()
            self._started = True
            self._thread = threading.Thread(target=self._loop, name="stage-d-orchestrator", daemon=True)
            self._thread.start()
            return True

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.tick()
            except Exception:
                logger.exception("StageDOrchestratorLoop tick failed; continuing on next interval.")
            self._stop_event.wait(self.interval_seconds)

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)
