# -*- coding: utf-8 -*-
"""
PR6 — Unified Publishing Manager reusing existing FoxProfile platform adapters.

HONEST INTEGRATION FACT (verified from repository inspection):
- Facebook: reuses `social_post/fanpage_post.py` (FoxProfile Meta Business Suite session).
- TikTok:   reuses `social_post/tiktok_post.py` (FoxProfile TikTok Studio session).
- YouTube:  reuses `social_post/youtube_post.py` (FoxProfile YouTube Studio session).
  NOTE: This repository does NOT currently implement YouTube Data API v3 OAuth2 video uploads.
  `YOUTUBE_API_KEY` exists only as an optional field in `social_manager/integrations.py` for
  comment discovery/read metadata. We do NOT fabricate an OAuth2 upload integration.

Safety guarantees:
- Independent per-platform publishing job records (`UNIQUE(content_id, platform)`).
- Atomic `BEGIN IMMEDIATE` claiming prevents duplicate publishing jobs.
- Never blindly retries `publishing`, `published`, or `uncertain`.
- Failure on one platform never erases success on another.
- Zero credentials, cookies, or browser sessions are deleted or modified.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"

PUBLISH_JOB_STATUSES = ("pending", "publishing", "published", "failed", "uncertain", "cancelled")
SUPPORTED_PLATFORMS = ("fanpage", "tiktok", "youtube")

PLATFORM_ADAPTER_INFO: dict[str, dict[str, str]] = {
    "fanpage": {
        "script": "social_post/fanpage_post.py",
        "auth_mechanism": "existing_foxprofile_browser_session",
        "requires_relogin": "false",
    },
    "tiktok": {
        "script": "social_post/tiktok_post.py",
        "auth_mechanism": "existing_foxprofile_browser_session",
        "requires_relogin": "false",
    },
    "youtube": {
        "script": "social_post/youtube_post.py",
        "auth_mechanism": "existing_foxprofile_browser_session (Data API v3 OAuth2 upload NOT present in repo)",
        "requires_relogin": "false",
    },
}

PUBLISHING_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS publishing_jobs (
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
);
CREATE INDEX IF NOT EXISTS idx_pub_jobs_content ON publishing_jobs(content_id);
CREATE INDEX IF NOT EXISTS idx_pub_jobs_status ON publishing_jobs(status, platform);
"""


def _now_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


def _norm_platform(p: str) -> str:
    v = (p or "").strip().lower()
    if v in ("fb", "facebook", "fanpage"):
        return "fanpage"
    return v


def build_legacy_command(platform: str, *, profile: str, video_path: str, caption: str = "", expect_channel: str = "") -> list[str]:
    """
    Builds argv targeting the existing `social_post/*_post.py` scripts so authenticated
    FoxProfile sessions, cookies, and account mappings are preserved verbatim.
    """
    plat = _norm_platform(platform)
    vp = Path(video_path)
    folder, fname = str(vp.parent), vp.name
    if plat == "tiktok":
        cmd = ["tiktok_post.py", "--profile", profile, "--folder", folder, "--file", fname]
        if caption:
            cmd += ["--caption", caption]
        return cmd
    if plat == "youtube":
        cmd = ["youtube_post.py", "--profile", profile, "--folder", folder, "--file", fname]
        if expect_channel:
            cmd += ["--expect-channel", expect_channel]
        return cmd
    if plat == "fanpage":
        return ["fanpage_post.py", "--profile", profile, "--plan", video_path]
    raise ValueError(f"Unsupported platform '{platform}'.")


class PublishingManager:
    """Unified, idempotent per-platform publishing orchestrator."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=20.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("BEGIN IMMEDIATE;")
            try:
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                try:
                    conn.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                raise
            finally:
                conn.close()

    def _init_db(self) -> None:
        with self._immediate_tx() as conn:
            for stmt in [s.strip() for s in PUBLISHING_SCHEMA_SQL.split(";") if s.strip()]:
                conn.execute(stmt)

    def ensure_job(self, content_id: str, platform: str, *, profile: str = "", video_path: str = "") -> tuple[dict[str, Any], bool]:
        """Creates at most one publishing job per `(content_id, platform)`."""
        plat = _norm_platform(platform)
        if plat not in SUPPORTED_PLATFORMS:
            raise ValueError(f"Unsupported platform '{platform}'. Expected one of {SUPPORTED_PLATFORMS}")
        job_id = f"pub:{content_id}:{plat}"
        ts = _now_iso()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO publishing_jobs(
                       publishing_job_id, content_id, platform, profile, video_path,
                       status, attempt_count, published_url, error_message, created_at, updated_at, published_at
                   ) VALUES(?, ?, ?, ?, ?, 'pending', 0, '', '', ?, ?, '')""",
                (job_id, content_id, plat, profile, video_path, ts, ts),
            )
            row = conn.execute("SELECT * FROM publishing_jobs WHERE publishing_job_id=?", (job_id,)).fetchone()
        return dict(row), cur.rowcount == 1

    def list_jobs(self, content_id: str = "", platform: str = "", limit: int = 50) -> list[dict[str, Any]]:
        clauses, params = [], []
        if content_id:
            clauses.append("content_id = ?")
            params.append(content_id)
        if platform:
            clauses.append("platform = ?")
            params.append(_norm_platform(platform))
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._immediate_tx() as conn:
            rows = conn.execute(f"SELECT * FROM publishing_jobs {where} ORDER BY created_at DESC LIMIT ?", params).fetchall()
        return [dict(r) for r in rows]

    def execute_job(
        self,
        content_id: str,
        platform: str,
        executor_fn: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        profile: str = "",
        video_path: str = "",
    ) -> dict[str, Any]:
        """
        Atomically claims and executes one platform publishing job.
        - Never executes jobs already in `publishing`, `published`, `uncertain`, or `cancelled`.
        - Exceptions during external execution become `uncertain` (NEVER blindly retried).
        """
        job, _ = self.ensure_job(content_id, platform, profile=profile, video_path=video_path)
        job_id = job["publishing_job_id"]
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """UPDATE publishing_jobs
                   SET status='publishing', attempt_count=attempt_count+1, updated_at=?
                   WHERE publishing_job_id=? AND status='pending'""",
                (_now_iso(), job_id),
            )
            if cur.rowcount != 1:
                row = conn.execute("SELECT * FROM publishing_jobs WHERE publishing_job_id=?", (job_id,)).fetchone()
                return {**dict(row), "skipped": True}
            claimed = dict(conn.execute("SELECT * FROM publishing_jobs WHERE publishing_job_id=?", (job_id,)).fetchone())

        try:
            res = executor_fn(claimed) or {}
            ok = bool(res.get("ok"))
            status = str(res.get("status") or ("published" if ok else "failed"))
            if status not in PUBLISH_JOB_STATUSES:
                status = "uncertain"
            url = str(res.get("url") or "")
            err = str(res.get("error") or "")[:400]
        except Exception as exc:
            status = "uncertain"
            url = ""
            err = f"{type(exc).__name__}: {exc}"[:400]

        ts = _now_iso()
        with self._immediate_tx() as conn:
            conn.execute(
                """UPDATE publishing_jobs
                   SET status=?, published_url=?, error_message=?,
                       published_at=CASE WHEN ?='published' THEN ? ELSE published_at END,
                       updated_at=?
                   WHERE publishing_job_id=? AND status='publishing'""",
                (status, url, err, status, ts, ts, job_id),
            )
            final = dict(conn.execute("SELECT * FROM publishing_jobs WHERE publishing_job_id=?", (job_id,)).fetchone())
        return {**final, "skipped": False}

    def retry_failed_job(self, publishing_job_id: str) -> dict[str, Any] | None:
        """Explicit owner action: resets ONLY a confirmed `failed` job back to `pending`."""
        with self._immediate_tx() as conn:
            cur = conn.execute(
                "UPDATE publishing_jobs SET status='pending', error_message='', updated_at=? WHERE publishing_job_id=? AND status='failed'",
                (_now_iso(), publishing_job_id),
            )
            if cur.rowcount != 1:
                return None
            return dict(conn.execute("SELECT * FROM publishing_jobs WHERE publishing_job_id=?", (publishing_job_id,)).fetchone())

    def publish_content(
        self,
        content_id: str,
        platforms: list[str],
        executor_fn: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        profile: str = "",
        video_path: str = "",
    ) -> dict[str, dict[str, Any]]:
        """Publishes independently to every requested platform; one failure never erases others."""
        results: dict[str, dict[str, Any]] = {}
        for plat in platforms:
            np = _norm_platform(plat)
            results[np] = self.execute_job(content_id, np, executor_fn, profile=profile, video_path=video_path)
        return results
