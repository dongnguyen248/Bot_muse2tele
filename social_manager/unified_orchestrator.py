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
from .master_strategy import DEFAULT_STRATEGY_CONFIG_PATH, MasterDailyCoordinator, load_master_strategy
from .content_strategy import (
    DEFAULT_MAX_DURATION_SECONDS,
    DEFAULT_MIN_DURATION_SECONDS,
    DEFAULT_TARGET_DURATION_SECONDS,
    ContentStrategyScheduler,
)
from .muse_dispatch import is_draft_media
from .orchestrator import SocialOrchestrator
from .publishing_manager import PublishingManager
from .source_manager import SourceManager
from .video_qa import ALLOWED_VIDEO_EXTS, probe_video_metadata, validate_video_qa

logger = logging.getLogger(__name__)
OWNERSHIP_KEY = "orchestrator_owner"
EPOCH_KEY = "orchestrator_epoch"
_probe_video_info = probe_video_metadata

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
        strategy_config_path: Path | str | None = None,
    ) -> None:
        self.social = SocialOrchestrator(db_path=db_path, social_data_dir=social_data_dir)
        if strategy_config is not None:
            resolved_cfg = strategy_config
            self.strategy_config_result: dict[str, Any] = {
                "status": "valid_enabled" if strategy_config.get("enabled") else "valid_disabled",
                "valid": True,
                "enabled": bool(strategy_config.get("enabled")),
                "errors": [],
                "config": dict(strategy_config),
            }
        else:
            loaded = load_master_strategy(strategy_config_path or DEFAULT_STRATEGY_CONFIG_PATH)
            self.strategy_config_result = loaded
            resolved_cfg = loaded["config"] if loaded.get("valid") else {"enabled": False}
        self.strategy = ContentStrategyScheduler(db_path=db_path, config=resolved_cfg)
        self.sources = SourceManager(db_path=db_path)
        self.publisher = PublishingManager(db_path=db_path)
        self.analytics = AnalyticsService(db_path=db_path, social_data_dir=social_data_dir)
        self.master = MasterDailyCoordinator(db_path=self.social.store.db_path)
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
            job = self.strategy.record_generation_result(job["id"], video_path=video_path, qa_fn=qa_fn or validate_video_qa) or job

        pub_results: dict[str, dict[str, Any]] = {}
        if publish_fn is not None and job["status"] == "completed" and job["qa_status"] == "passed":
            targets = platforms or ["fanpage", "tiktok", "youtube"]
            from .publishing_guard import load_channel_topics
            ch_topics, _ch_err = load_channel_topics()
            pub_results = self.publisher.publish_content(
                job["job_key"],
                targets,
                publish_fn,
                profile=profile,
                video_path=job["video_path"],
                content_category=str(job.get("category") or ""),
                content_metadata={"topic": job.get("topic_label") or "", "category": job.get("category") or ""},
                channel_topics=ch_topics if not _ch_err else None,
                enforce_route_guard=True,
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
    - When `canary_guard` + `canary_id` are supplied, strictly enforces `max_jobs=1`
      and locks permanently once the canary reaches a terminal state.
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
        canary_guard: Any | None = None,
        canary_id: str = "",
        expected_epoch: int | None = None,
        video_queue_root: Path | str | None = None,
        quota_monitor: Any | None = None,
        quota_snapshot_fn: Callable[[str], dict[str, Any] | None] | None = None,
        quota_reassess_interval_seconds: float = 86400.0,
        notify_fn: Callable[[str], bool] | None = None,
        stale_dispatch_alert_seconds: float = 7200.0,
    ) -> None:
        self.manager = manager
        self.profile = profile
        self.config = dict(config or {})
        self.interval_seconds = max(10.0, float(interval_seconds))
        self.dispatch_fn = dispatch_fn
        self.publish_fn = publish_fn
        self.canary_guard = canary_guard
        self.canary_id = str(canary_id or "").strip()
        self.expected_epoch = int(expected_epoch) if expected_epoch is not None else None
        self.video_queue_root = Path(video_queue_root) if video_queue_root else None
        self.quota_monitor = quota_monitor
        self.quota_snapshot_fn = quota_snapshot_fn
        self.quota_reassess_interval_seconds = float(quota_reassess_interval_seconds)
        self.notify_fn = notify_fn
        self.stale_dispatch_alert_seconds = max(60.0, float(stale_dispatch_alert_seconds))
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._started = False

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def _default_qa(self, video_path: str | Path) -> tuple[bool, str]:
        return validate_video_qa(
            video_path,
            min_duration_seconds=float(self.config.get("min_duration_seconds") or DEFAULT_MIN_DURATION_SECONDS),
            max_duration_seconds=float(self.config.get("max_duration_seconds") or DEFAULT_MAX_DURATION_SECONDS),
            require_audio=bool(self.config.get("require_audio", True)),
        )

    def tick(self, now: datetime | None = None) -> dict[str, Any]:
        if self.manager.get_owner() != "channel_manager":
            return {"status": "blocked_not_owner", "ran": False}
        if self.canary_guard is not None:
            if not self.canary_id:
                return {"status": "canary_not_armed", "ran": False}
            guard_row = self.canary_guard.get(self.canary_id)
            if not guard_row:
                return {"status": "canary_not_found", "ran": False}
            if guard_row["state"] in ("completed", "failed", "uncertain", "disarmed"):
                return {"status": f"canary_locked_{guard_row['state']}", "ran": False}
            # Preview today's job key before claiming/enqueueing a second job
            today_job = self.manager.strategy.get_today_job(self.profile, now=now)
            if today_job:
                claim = self.canary_guard.try_claim(self.canary_id, today_job["job_key"])
                if not claim.get("allowed"):
                    return {"status": str(claim.get("reason") or "canary_blocked"), "ran": False}
            elif guard_row["state"] != "armed" or int(guard_row["claimed_count"]) >= int(guard_row["max_jobs"]):
                return {"status": "canary_limit_reached", "ran": False}
        out: dict[str, Any] = {"status": "ok", "ran": False}
        if self.config.get("content_strategy_enabled") and self.profile:
            # First reconcile any previously dispatched job whose finished non-draft MP4 has arrived on disk.
            if self.video_queue_root is not None:
                auto_done = self._try_complete_pending_dispatch(now=now)
                if auto_done is not None:
                    out["auto_completed"] = auto_done
            try:
                cycle = self.manager.run_daily_cycle(
                    self.profile,
                    now=now,
                    dispatch_fn=self._guarded_dispatch if self.canary_guard is not None and self.dispatch_fn is not None else self.dispatch_fn,
                    qa_fn=self._default_qa,
                    publish_fn=self.publish_fn,
                )
            except Exception as exc:
                if self.canary_guard is not None and self.canary_id:
                    self.canary_guard.mark_terminal(self.canary_id, "uncertain", note=f"tick_exception: {type(exc).__name__}: {exc}")
                raise
            out["cycle"] = cycle
            out["ran"] = bool(cycle.get("ran"))
            job = cycle.get("job") or {}
            if self.canary_guard is not None and job:
                if job.get("status") in ("failed", "uncertain"):
                    self.canary_guard.mark_terminal(self.canary_id, str(job["status"]), note=str(job.get("last_error") or ""))
                elif job.get("status") == "completed" and cycle.get("publish_results"):
                    pub_states = [str((r or {}).get("status") or "") for r in cycle["publish_results"].values()]
                    if any(s == "uncertain" for s in pub_states):
                        self.canary_guard.mark_terminal(self.canary_id, "uncertain", note="publish_uncertain")
                    elif all(s == "published" for s in pub_states):
                        self.canary_guard.mark_terminal(self.canary_id, "completed", note="all_platforms_published")
                    elif all(s in ("published", "failed") for s in pub_states):
                        self.canary_guard.mark_terminal(self.canary_id, "failed", note="partial_or_full_publish_failure")
        if self.config.get("analytics_enabled"):
            out["analytics"] = self.manager.analytics.ingest_stats_dir()
        if self.quota_monitor is not None and self.quota_snapshot_fn is not None:
            profs = [str(p).strip() for p in (self.config.get("muse_profiles") or ([self.profile] if self.profile else [])) if str(p).strip()]
            if profs:
                try:
                    out["quota_reassessment"] = self.quota_monitor.reassess_profiles(
                        profs,
                        self.quota_snapshot_fn,
                        min_interval_seconds=self.quota_reassess_interval_seconds,
                        now=now,
                    )
                except Exception as exc:
                    logging.getLogger(__name__).exception(
                        "StageDOrchestratorLoop quota reassessment failed; continuing loop."
                    )
                    out["quota_reassessment_error"] = f"{type(exc).__name__}: {exc}"[:200]
        return out

    def _try_complete_pending_dispatch(self, now: datetime | None = None) -> dict[str, Any] | None:
        """Scans `video_queue_root/<dispatch_profile>/` for a finished non-draft MP4 matching a dispatched job."""
        if not self.video_queue_root or not self.video_queue_root.is_dir():
            return None
        with self.manager.strategy._immediate_tx() as conn:
            row = conn.execute(
                "SELECT * FROM content_strategy_jobs WHERE profile=? AND status='dispatched' ORDER BY id DESC LIMIT 1",
                (self.profile,),
            ).fetchone()
            if not row:
                return None
            job = dict(row)
            has_log = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='muse_dispatch_log'").fetchone()
            if not has_log:
                return None
            disp = conn.execute("SELECT * FROM muse_dispatch_log WHERE job_key=?", (job["job_key"],)).fetchone()
            if not disp:
                return None
            disp = dict(disp)
        if str(disp.get("status") or "") not in ("submitted", "generating"):
            return None
        try:
            disp_ts = datetime.fromisoformat(str(disp.get("dispatched_at") or "")).timestamp()
        except ValueError:
            return None
        target_dir = self.video_queue_root / str(disp.get("profile") or self.profile)
        if not target_dir.is_dir():
            return None
        cur_ts = (now.timestamp() if now is not None else datetime.now().timestamp())
        already_used: set[str] = set()
        with self.manager.publisher._immediate_tx() as conn:
            has_pub = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='publishing_jobs'"
            ).fetchone()
            if has_pub:
                for prow in conn.execute(
                    "SELECT video_path FROM publishing_jobs WHERE status IN ('publishing','published','uncertain') AND video_path != ''"
                ).fetchall():
                    vp = str(prow["video_path"] or "").strip()
                    if vp:
                        already_used.add(Path(vp).name.lower())
                        already_used.add(vp.lower())
        candidates: list[Path] = []
        for mp4 in target_dir.iterdir():
            if not mp4.is_file() or mp4.suffix.lower() not in ALLOWED_VIDEO_EXTS:
                continue
            if is_draft_media(mp4.name):
                continue
            if mp4.name.lower() in already_used or str(mp4).lower() in already_used:
                continue
            st = mp4.stat()
            if st.st_size < 1_000_000:
                continue
            if st.st_mtime <= disp_ts:
                continue
            if cur_ts - st.st_mtime < 10.0:
                continue
            if not mp4.with_suffix(".post.json").is_file():
                continue
            candidates.append(mp4)
        if not candidates:
            self._maybe_alert_stale_dispatch(job, disp, disp_ts, cur_ts)
            return None
        candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
        chosen = candidates[0]
        logging.getLogger(__name__).info(
            "StageDOrchestratorLoop auto-completing job_id=%s key=%s with %s",
            job["id"], job["job_key"], chosen,
        )
        return self.complete_and_publish(int(job["id"]), str(chosen))

    def _maybe_alert_stale_dispatch(
        self,
        job: dict[str, Any],
        disp: dict[str, Any],
        disp_ts: float,
        cur_ts: float,
    ) -> bool:
        """Sends a single deduplicated Telegram alert when a dispatched job waits past stale_dispatch_alert_seconds."""
        elapsed = cur_ts - disp_ts
        if elapsed < self.stale_dispatch_alert_seconds or self.notify_fn is None:
            return False
        job_key = str(job.get("job_key") or "").strip()
        if not job_key:
            return False
        setting_key = "stale_dispatch_alerted_keys"
        with self.manager.strategy._immediate_tx() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key=?", (setting_key,)).fetchone()
            try:
                alerted = json.loads(row["value"]) if row else []
                if not isinstance(alerted, list):
                    alerted = []
            except (TypeError, ValueError):
                alerted = []
            if job_key in alerted:
                return False
        hours = elapsed / 3600.0
        msg = (
            f"⚠️ Job tạo video bị treo quá {hours:.1f} giờ chưa có file .mp4 thành phẩm\n"
            f"• Job: {job_key}\n"
            f"• Chủ đề: {job.get('category', '')} — {job.get('theme', '')}\n"
            f"• Profile Muse: {disp.get('profile') or self.profile}\n"
            f"• Trạng thái dispatch: {disp.get('status', '')}\n"
            "• Gợi ý: mở topic Muse để kiểm tra (bị chặn an toàn, hết quota tuần, hay mới có bản -draft.mp4)."
        )
        try:
            sent = bool(self.notify_fn(msg))
        except Exception:
            logging.getLogger(__name__).exception("Stale dispatch alert failed for job_key=%s", job_key)
            return False
        if sent:
            with self.manager.strategy._immediate_tx() as conn:
                row = conn.execute("SELECT value FROM settings WHERE key=?", (setting_key,)).fetchone()
                try:
                    alerted = json.loads(row["value"]) if row else []
                    if not isinstance(alerted, list):
                        alerted = []
                except (TypeError, ValueError):
                    alerted = []
                if job_key not in alerted:
                    alerted.append(job_key)
                    alerted = alerted[-100:]
                conn.execute(
                    """INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?)
                       ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                    (setting_key, json.dumps(alerted, ensure_ascii=False), datetime.now().isoformat(timespec="seconds")),
                )
        return sent

    def _guarded_dispatch(self, job: dict[str, Any]) -> bool:
        if self.canary_guard is not None:
            claim = self.canary_guard.try_claim(self.canary_id, str(job.get("job_key") or ""))
            if not claim.get("allowed"):
                return False
        assert self.dispatch_fn is not None
        return bool(self.dispatch_fn(job))

    def _check_authorization(self, job_key: str = "", *, epoch_override: int | None = None) -> tuple[bool, str, int]:
        """Single-snapshot atomic owner, epoch, and canary guard authorization check (Stage D.11)."""
        db_path = getattr(self.manager, "db_path", None) or getattr(getattr(self.manager, "strategy", None), "db_path", None)
        want_epoch = epoch_override if epoch_override is not None else self.expected_epoch
        if db_path and Path(db_path).is_file():
            conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            try:
                conn.execute("PRAGMA busy_timeout=15000;")
                conn.execute("BEGIN IMMEDIATE;")
                owner_row = conn.execute("SELECT value FROM settings WHERE key=?", (OWNERSHIP_KEY,)).fetchone()
                epoch_row = conn.execute("SELECT value FROM settings WHERE key=?", (EPOCH_KEY,)).fetchone()
                owner = str(json.loads(owner_row["value"]) if owner_row else "legacy").strip().lower()
                epoch = int(json.loads(epoch_row["value"])) if epoch_row else 0
                if owner != "channel_manager":
                    return False, "blocked_not_owner", epoch
                if want_epoch is not None and epoch != want_epoch:
                    return False, "blocked_epoch_changed", epoch
                if self.canary_guard is not None and Path(getattr(self.canary_guard, "db_path", "")).resolve() == Path(db_path).resolve():
                    if not self.canary_id:
                        return False, "canary_not_armed", epoch
                    has_tbl = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='canary_guards'").fetchone()
                    if not has_tbl:
                        return False, "canary_not_found", epoch
                    guard_row = conn.execute("SELECT * FROM canary_guards WHERE canary_id=?", (self.canary_id,)).fetchone()
                    if not guard_row:
                        return False, "canary_not_found", epoch
                    state = str(guard_row["state"] or "")
                    if state in ("completed", "failed", "uncertain", "disarmed"):
                        return False, f"canary_locked_{state}", epoch
                    if state not in ("armed", "active"):
                        return False, f"canary_invalid_state_{state}", epoch
                    claimed_key = str(guard_row["claimed_job_key"] or "")
                    if job_key and claimed_key != job_key:
                        return False, "canary_job_mismatch", epoch
                conn.execute("COMMIT;")
                return True, "ok", epoch
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                return False, "auth_check_error", 0
            finally:
                conn.close()
        if self.manager.get_owner() != "channel_manager":
            return False, "blocked_not_owner", 0
        epoch = self.manager.get_epoch()
        if want_epoch is not None and epoch != want_epoch:
            return False, "blocked_epoch_changed", epoch
        return True, "ok", epoch

    def complete_and_publish(
        self,
        job_id: int,
        video_path: str,
        *,
        platforms: list[str] | None = None,
        qa_fn: Callable[[str], tuple[bool, str]] | None = None,
    ) -> dict[str, Any]:
        """Connects finished video -> QA gate -> per-platform publishing -> canary terminal lock."""
        with self._lock:
            # Look up job BEFORE mutating anything so wrong job_id can never bypass canary_job_mismatch
            with self.manager.strategy._immediate_tx() as conn:
                pre_row = conn.execute("SELECT id, job_key FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone()
            pre_key = str(pre_row["job_key"]) if pre_row else ""
            auth_ok, auth_reason, epoch_at_entry = self._check_authorization(pre_key)
            if not auth_ok:
                return {"status": auth_reason, "publish_results": {}}
            if not pre_row:
                return {"status": "job_not_found", "publish_results": {}}
            qa_checker = qa_fn or self._default_qa
            try:
                job = self.manager.strategy.record_generation_result(job_id, video_path=video_path, qa_fn=qa_checker)
                if not job:
                    return {"status": "job_not_found", "publish_results": {}}
                auth_ok, auth_reason, _ = self._check_authorization(str(job.get("job_key") or ""), epoch_override=epoch_at_entry)
                if not auth_ok:
                    return {"status": auth_reason, "job": job, "publish_results": {}}
                if self.dispatch_fn is not None and hasattr(self.dispatch_fn, "complete_generation"):
                    disp_rec = self.dispatch_fn.complete_generation(job["job_key"], video_path, qa_fn=qa_checker)
                    if job.get("status") == "completed" and isinstance(disp_rec, dict) and disp_rec.get("status") != "completed":
                        return {"status": f"dispatch_{disp_rec.get('status')}", "job": job, "publish_results": {}}
                pub_results: dict[str, dict[str, Any]] = {}
                if job.get("status") == "completed" and job.get("qa_status") == "passed" and self.publish_fn is not None:
                    targets = platforms or ["fanpage", "tiktok", "youtube"]
                    for plat in targets:
                        re_ok, re_reason, _ = self._check_authorization(str(job.get("job_key") or ""), epoch_override=epoch_at_entry)
                        if not re_ok:
                            return {"status": re_reason, "job": job, "publish_results": pub_results}
                        res_plat = self.manager.publisher.execute_job(
                            job["job_key"],
                            plat,
                            self.publish_fn,
                            profile=self.profile,
                            video_path=job["video_path"],
                        )
                        pub_results[str(res_plat.get("platform") or plat)] = res_plat
            except Exception as exc:
                if self.canary_guard is not None and self.canary_id:
                    self.canary_guard.mark_terminal(self.canary_id, "uncertain", note=f"complete_exception: {type(exc).__name__}: {exc}")
                raise
            if self.canary_guard is not None and self.canary_id:
                if job.get("status") in ("failed", "uncertain"):
                    self.canary_guard.mark_terminal(self.canary_id, str(job["status"]), note=str(job.get("qa_notes") or job.get("last_error") or ""))
                elif pub_results:
                    pub_states = [str((r or {}).get("status") or "") for r in pub_results.values()]
                    if any(s == "uncertain" for s in pub_states):
                        self.canary_guard.mark_terminal(self.canary_id, "uncertain", note="publish_uncertain")
                    elif all(s == "published" for s in pub_states):
                        self.canary_guard.mark_terminal(self.canary_id, "completed", note="all_platforms_published")
                    elif all(s in ("published", "failed") for s in pub_states):
                        self.canary_guard.mark_terminal(self.canary_id, "failed", note="partial_or_full_publish_failure")
            return {"status": str(job.get("status")), "job": job, "publish_results": pub_results}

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
