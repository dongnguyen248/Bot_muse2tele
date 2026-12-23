# -*- coding: utf-8 -*-
"""
Optional, backward-compatible Content Strategy Scheduler for Muse2Tele.

Production-hardened design:
- Disabled by default (`enabled: False`) so existing workflows are 100% preserved.
- Multi-process safe atomic claiming via SQLite `BEGIN IMMEDIATE` (WAL mode).
- Strict global concurrency limit (`max_concurrent_jobs = 1` by default).
- Explicit job states: pending | running | dispatched | completed | failed | uncertain | cancelled.
- Never auto-retries interrupted/timed-out/exceptioned jobs (moves to `uncertain` to prevent duplicate videos).
- Consistent `Asia/Ho_Chi_Minh` timezone for daily scheduling and date boundaries.
- Built-in WAL-safe SQLite Online Backup API helper (`backup_database`).
- Diverse, non-repetitive themes for `fitness` and `life_philosophy`.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"

VALID_STATUSES = (
    "pending",
    "running",
    "dispatched",
    "completed",
    "failed",
    "uncertain",
    "cancelled",
)

DEFAULT_CATEGORIES: dict[str, dict[str, Any]] = {
    "fitness": {
        "enabled": False,
        "topic_label": "Daily Home Fit",
        "per_day": 1,
        "window_hours": [6, 22],
        "seed_themes": [
            "20-second beginner bodyweight squat form check (no equipment)",
            "Low-impact side-step cardio to boost energy without jumping",
            "Wall push-up progression for beginners building upper-body control",
            "Glute bridge activation: slowing down the top pause",
            "Standing core stability routine with zero floor work",
            "5-minute morning neck, shoulder, and hip mobility reset",
            "Forearm plank alignment cues: neutral neck and steady breathing",
            "Why walking after meals supports consistency more than extreme workouts",
        ],
    },
    "life_philosophy": {
        "enabled": False,
        "topic_label": "Life Philosophy",
        "per_day": 1,
        "window_hours": [7, 22],
        "seed_themes": [
            "Discipline is often quieter than motivation: the value of ordinary days",
            "Outgrowing comparison by measuring who you were six months ago",
            "Not every opinion deserves a reaction: protecting mental clarity",
            "How small unglamorous habits quietly reshape the direction of a year",
            "Learning to pause between feeling an impulse and acting on it",
            "Accepting slow progress when building something meant to last",
            "The difference between being busy all day and moving forward intentionally",
            "Choosing rest before burnout forces you to stop",
        ],
    },
}

DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "max_concurrent_jobs": 1,
    "stale_running_seconds": 3600,
    "max_attempts": 3,
    "categories": DEFAULT_CATEGORIES,
}

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS content_strategy_jobs (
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
    claimed_by TEXT NOT NULL DEFAULT '',
    last_error TEXT NOT NULL DEFAULT '',
    started_at REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cs_jobs_status ON content_strategy_jobs(status, id);
CREATE INDEX IF NOT EXISTS idx_cs_jobs_profile_cat ON content_strategy_jobs(profile, category, id);
"""


def now_vn(now: datetime | None = None) -> datetime:
    """Always returns an aware datetime in Asia/Ho_Chi_Minh."""
    if now is None:
        return datetime.now(VN_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=VN_TZ)
    return now.astimezone(VN_TZ)


def _now_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


def backup_database(src_db: Path | str, dest_db: Path | str) -> Path:
    """WAL-safe backup using SQLite Online Backup API (safe while processes are active)."""
    src = Path(src_db)
    dst = Path(dest_db)
    dst.parent.mkdir(parents=True, exist_ok=True)
    src_conn = sqlite3.connect(str(src), timeout=15.0)
    dst_conn = sqlite3.connect(str(dst), timeout=15.0)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()
    return dst


def load_strategy_config(path: Path | str | None = None) -> dict[str, Any]:
    """Loads optional JSON config. Missing/corrupt file safely returns disabled defaults."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if not path:
        return cfg
    p = Path(path)
    if not p.is_file():
        return cfg
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return cfg
    if not isinstance(raw, dict):
        return cfg
    cfg["enabled"] = bool(raw.get("enabled", False))
    cfg["max_concurrent_jobs"] = max(1, int(raw.get("max_concurrent_jobs") or 1))
    cfg["stale_running_seconds"] = max(60, int(raw.get("stale_running_seconds") or 3600))
    cfg["max_attempts"] = max(1, int(raw.get("max_attempts") or 3))
    raw_cats = raw.get("categories")
    if isinstance(raw_cats, dict):
        for name, val in raw_cats.items():
            if not isinstance(val, dict):
                continue
            base = dict(cfg["categories"].get(name) or {
                "enabled": False,
                "topic_label": name,
                "per_day": 1,
                "window_hours": [7, 22],
                "seed_themes": [],
            })
            base.update(val)
            cfg["categories"][name] = base
    return cfg


def build_category_prompt(
    profile: str,
    category: str,
    theme: str,
    topic_label: str,
    character_block: str = "",
) -> str:
    """Builds a distinct, category-appropriate video generation prompt."""
    header = (
        f"[Content Strategy: {category}] Create 1 NEW short vertical video "
        f"(9:16, 1080x1920, 20-45s) for profile '{profile}' — topic \"{topic_label}\"."
    )
    if category == "life_philosophy":
        body = (
            f"Theme: {theme}\n"
            "Tone: calm, reflective, grounded, authentic storytelling (no generic motivational slogans, no toxic positivity, no preachy clichés).\n"
            "Structure:\n"
            "- 0-3s hook: a quiet, relatable observation or honest question.\n"
            "- Middle: one concrete everyday moment or metaphor illustrating the perspective.\n"
            "- Ending: a thoughtful takeaway line with space to reflect.\n"
            "Visuals: calm natural lighting, unhurried pacing, clean readable captions, soft ambient audio."
        )
    else:
        body = (
            f"Theme: {theme}\n"
            "Tone: encouraging, practical, beginner-friendly, evidence-aware fitness coach.\n"
            "Safety: NO spot-reduction myths, NO guaranteed rapid weight-loss claims, NO medical advice or unsafe challenges.\n"
            "Structure:\n"
            "- 0-3s hook: clear movement preview and practical benefit.\n"
            "- Middle: slow controlled form cues, breathing reminders, and easy regression option.\n"
            "- Ending: brief recap encouraging sustainable daily consistency.\n"
            "Visuals: bright home setting, clear full-body framing, upbeat clean audio, readable captions."
        )
    parts = [header]
    if character_block.strip():
        parts.append(character_block.strip())
    parts.append(body)
    parts.append(f'Output: submit VIDEO: <file.mp4> - <link> and POSTKIT with "topic": "{topic_label}".')
    return "\n\n".join(parts)


class ContentStrategyScheduler:
    """Multi-process-safe, persistent scheduler for independent Fitness and Life Philosophy content."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        config_path: Path | str | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.config_path = Path(config_path) if config_path else None
        self._explicit_config = config
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        """Acquires SQLite RESERVED write lock immediately so multiple processes cannot race."""
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=20.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=15000;")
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
            conn.execute("CREATE TABLE IF NOT EXISTS _cs_schema_init (k TEXT PRIMARY KEY)")
            for stmt in [s.strip() for s in SCHEMA_SQL.split(";") if s.strip()]:
                conn.execute(stmt)
            # Backward-compatible additive column check if upgrading from v1 draft table
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(content_strategy_jobs)").fetchall()}
            if "claimed_by" not in cols:
                conn.execute("ALTER TABLE content_strategy_jobs ADD COLUMN claimed_by TEXT NOT NULL DEFAULT ''")

    def get_config(self) -> dict[str, Any]:
        if self._explicit_config is not None:
            return json.loads(json.dumps(self._explicit_config))
        return load_strategy_config(self.config_path)

    def _count_running(self, conn: sqlite3.Connection) -> int:
        row = conn.execute("SELECT COUNT(*) AS n FROM content_strategy_jobs WHERE status='running'").fetchone()
        return int(row["n"]) if row else 0

    def _pick_theme(self, conn: sqlite3.Connection, profile: str, category: str, themes: list[str], seed: int) -> str:
        if not themes:
            return f"Daily {category} video"
        rows = conn.execute(
            "SELECT theme FROM content_strategy_jobs WHERE profile=? AND category=? ORDER BY id DESC LIMIT ?",
            (profile, category, max(1, len(themes) - 1)),
        ).fetchall()
        recent = {r["theme"] for r in rows}
        for offset in range(len(themes)):
            candidate = themes[(seed + offset) % len(themes)]
            if candidate not in recent:
                return candidate
        return themes[seed % len(themes)]

    def recover_interrupted(self, now_ts: float | None = None) -> int:
        """
        Safely moves stale `running` jobs to `uncertain` (NEVER auto-retries to `pending`!)
        so an interrupted Muse session cannot accidentally generate duplicate videos.
        """
        cfg = self.get_config()
        stale_sec = float(cfg.get("stale_running_seconds") or 3600)
        cutoff = (now_ts if now_ts is not None else time.time()) - stale_sec
        recovered = 0
        with self._immediate_tx() as conn:
            rows = conn.execute(
                "SELECT id FROM content_strategy_jobs WHERE status='running' AND (started_at IS NULL OR started_at <= ?)",
                (cutoff,),
            ).fetchall()
            for r in rows:
                conn.execute(
                    "UPDATE content_strategy_jobs SET status='uncertain', started_at=NULL, last_error=?, updated_at=? WHERE id=?",
                    ("interrupted_check_muse_before_retry", _now_iso(), r["id"]),
                )
                recovered += 1
        return recovered

    def resolve_uncertain(self, job_id: int, outcome: str) -> dict[str, Any] | None:
        """
        Explicit operator/reconciler resolution for `uncertain` jobs:
        - outcome='completed' -> marks completed (no retry)
        - outcome='failed'    -> marks failed (no retry)
        - outcome='retry'     -> returns to pending ONLY if attempts < max_attempts
        """
        if outcome not in ("completed", "failed", "retry"):
            raise ValueError("outcome must be 'completed', 'failed', or 'retry'")
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                return None
            if outcome == "retry":
                next_status = "pending" if int(row["attempts"]) < int(row["max_attempts"]) else "failed"
            else:
                next_status = outcome
            conn.execute(
                "UPDATE content_strategy_jobs SET status=?, started_at=NULL, claimed_by='', updated_at=? WHERE id=?",
                (next_status, _now_iso(), job_id),
            )
            return dict(conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone())

    def enqueue_daily_jobs(
        self,
        profile: str,
        now: datetime | None = None,
        character_block: str = "",
    ) -> list[dict[str, Any]]:
        """Creates missing daily jobs for enabled categories using Asia/Ho_Chi_Minh timezone."""
        cfg = self.get_config()
        if not cfg.get("enabled"):
            return []
        cur_dt = now_vn(now)
        day = cur_dt.strftime("%Y-%m-%d")
        hour = cur_dt.hour
        created_jobs: list[dict[str, Any]] = []
        with self._immediate_tx() as conn:
            for category, cat_cfg in (cfg.get("categories") or {}).items():
                if not isinstance(cat_cfg, dict) or not cat_cfg.get("enabled"):
                    continue
                win = cat_cfg.get("window_hours") or [0, 24]
                if not (int(win[0]) <= hour < int(win[1])):
                    continue
                per_day = max(0, int(cat_cfg.get("per_day") or 0))
                themes = list(cat_cfg.get("seed_themes") or [f"Daily {category} video"])
                topic_label = str(cat_cfg.get("topic_label") or category)
                for slot in range(1, per_day + 1):
                    job_key = f"{profile}:{category}:{day}:{slot}"
                    exists = conn.execute("SELECT 1 FROM content_strategy_jobs WHERE job_key=?", (job_key,)).fetchone()
                    if exists:
                        continue
                    theme = self._pick_theme(conn, profile, category, themes, cur_dt.toordinal() + slot - 1)
                    prompt = build_category_prompt(profile, category, theme, topic_label, character_block)
                    ts = _now_iso()
                    cur = conn.execute(
                        """INSERT OR IGNORE INTO content_strategy_jobs(
                               job_key, profile, category, topic_label, day, slot, theme, prompt,
                               status, attempts, max_attempts, created_at, updated_at
                           ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)""",
                        (
                            job_key, profile, category, topic_label, day, slot, theme, prompt,
                            int(cfg.get("max_attempts") or 3), ts, ts,
                        ),
                    )
                    if cur.rowcount == 1:
                        created_jobs.append({
                            "id": int(cur.lastrowid),
                            "job_key": job_key,
                            "profile": profile,
                            "category": category,
                            "topic_label": topic_label,
                            "day": day,
                            "slot": slot,
                            "theme": theme,
                        })
        return created_jobs

    def dispatch_next(
        self,
        dispatch_fn: Callable[[dict[str, Any]], bool],
        now_ts: float | None = None,
        worker_id: str = "",
    ) -> dict[str, Any] | None:
        """
        Atomically claims and dispatches at most 1 job across ALL processes (BEGIN IMMEDIATE).
        - If `dispatch_fn` returns True  -> status='dispatched'.
        - If `dispatch_fn` returns False -> cleanly NOT submitted; retry if attempts < max_attempts else 'failed'.
        - If `dispatch_fn` raises        -> submission outcome unknown; status='uncertain' (NO blind retry!).
        """
        cfg = self.get_config()
        if not cfg.get("enabled"):
            return None
        max_conc = max(1, int(cfg.get("max_concurrent_jobs") or 1))
        ts_num = now_ts if now_ts is not None else time.time()
        claim_owner = worker_id or f"pid:{os.getpid()}:thr:{threading.get_ident()}"
        job: dict[str, Any] | None = None

        with self._immediate_tx() as conn:
            if self._count_running(conn) >= max_conc:
                return None
            row = conn.execute(
                "SELECT * FROM content_strategy_jobs WHERE status='pending' ORDER BY id ASC LIMIT 1"
            ).fetchone()
            if not row:
                return None
            job = dict(row)
            conn.execute(
                """UPDATE content_strategy_jobs
                   SET status='running', attempts=attempts+1, started_at=?, claimed_by=?, updated_at=?
                   WHERE id=? AND status='pending'""",
                (ts_num, claim_owner, _now_iso(), job["id"]),
            )
            job["attempts"] = int(job["attempts"]) + 1
            job["status"] = "running"
            job["claimed_by"] = claim_owner

        try:
            ok = bool(dispatch_fn(job))
        except Exception as exc:
            err_msg = f"uncertain_after_dispatch_error: {exc}"[:400]
            with self._immediate_tx() as conn:
                conn.execute(
                    "UPDATE content_strategy_jobs SET status='uncertain', started_at=NULL, last_error=?, updated_at=? WHERE id=?",
                    (err_msg, _now_iso(), job["id"]),
                )
            job["status"] = "uncertain"
            job["last_error"] = err_msg
            return job

        with self._immediate_tx() as conn:
            if ok:
                final_status = "dispatched"
            else:
                final_status = "failed" if job["attempts"] >= int(job["max_attempts"]) else "pending"
            conn.execute(
                "UPDATE content_strategy_jobs SET status=?, started_at=NULL, claimed_by='', updated_at=? WHERE id=?",
                (final_status, _now_iso(), job["id"]),
            )
        job["status"] = final_status
        return job

    def list_jobs(self, status: str = "", category: str = "", limit: int = 20) -> list[dict[str, Any]]:
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if category:
            clauses.append("category = ?")
            params.append(category)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._immediate_tx() as conn:
            rows = conn.execute(
                f"SELECT * FROM content_strategy_jobs {where} ORDER BY id DESC LIMIT ?", params
            ).fetchall()
        return [dict(r) for r in rows]
