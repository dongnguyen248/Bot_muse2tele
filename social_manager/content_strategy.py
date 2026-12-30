# -*- coding: utf-8 -*-
"""
PR 2: Production Content Automation Core for Life Philosophy & Fitness.

Design guarantees:
- Disabled by default (`enabled: False`); importing starts ZERO background workers or Muse calls.
- EXACTLY ONE video per calendar day (`Asia/Ho_Chi_Minh`) with deterministic alternating rotation:
  Day 1: life_philosophy -> Day 2: fitness -> Day 3: life_philosophy -> ... (anchored by `rotation_start_date`).
- One fixed character reused across BOTH categories (character metadata passed explicitly from existing Muse config).
- Multi-process safe atomic claiming via SQLite `BEGIN IMMEDIATE` (WAL mode).
- Separate Generation states (`pending`, `running`, `dispatched`, `completed`, `failed`, `uncertain`, `cancelled`)
  and Publishing states (`not_started`, `publishing`, `published`, `publish_failed`, `publish_uncertain`).
- Generation timeout/exception -> `uncertain` (NEVER blindly retried).
- Confirmed generation failure (`False`) -> bounded retry with configurable backoff up to `max_attempts`.
- QA failure -> blocks publishing; bounded regeneration on the SAME daily job (never creates a second daily video).
- Publishing failure -> retries publishing the SAME `video_path` with unique `publish_key`; never regenerates video.
- Per-platform publication tracking prevents duplicate posts and refuses blind retry on `publish_uncertain`.
- Built-in WAL-safe SQLite Online Backup API helper (`backup_database`).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"

GEN_STATUSES = (
    "pending",
    "running",
    "dispatched",
    "completed",
    "failed",
    "uncertain",
    "cancelled",
)

PUBLISH_STATUSES = (
    "not_started",
    "publishing",
    "published",
    "publish_failed",
    "publish_uncertain",
)

DEFAULT_ROTATION = ("life_philosophy", "fitness")
DEFAULT_TARGET_DURATION_SECONDS = 30
DEFAULT_MIN_DURATION_SECONDS = 28
DEFAULT_MAX_DURATION_SECONDS = 32

DEFAULT_CATEGORIES: dict[str, dict[str, Any]] = {
    "fitness": {
        "enabled": False,
        "topic_label": "Daily Home Fit",
        "per_day": 1,
        "window_hours": [6, 22],
        "seed_themes": [
            "30-second beginner bodyweight squat form check (no equipment)",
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
            "Keeping one small promise to yourself each morning builds self-trust",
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
    "retry_backoff_seconds": 300,
    "max_qa_attempts": 2,
    "target_duration_seconds": DEFAULT_TARGET_DURATION_SECONDS,
    "min_duration_seconds": DEFAULT_MIN_DURATION_SECONDS,
    "max_duration_seconds": DEFAULT_MAX_DURATION_SECONDS,
    "rotation_start_date": "2026-12-23",
    "rotation": list(DEFAULT_ROTATION),
    "daily_window_hours": [6, 22],
    "platforms": ["fanpage", "tiktok", "youtube"],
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
    next_retry_at REAL,
    session_id TEXT NOT NULL DEFAULT '',
    character_ref TEXT NOT NULL DEFAULT '',
    qa_status TEXT NOT NULL DEFAULT 'not_started',
    qa_notes TEXT NOT NULL DEFAULT '',
    qa_attempts INTEGER NOT NULL DEFAULT 0,
    max_qa_attempts INTEGER NOT NULL DEFAULT 2,
    video_path TEXT NOT NULL DEFAULT '',
    publish_status TEXT NOT NULL DEFAULT 'not_started',
    publish_attempts INTEGER NOT NULL DEFAULT 0,
    publish_key TEXT NOT NULL DEFAULT '',
    platform_results TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cs_jobs_status ON content_strategy_jobs(status, id);
CREATE INDEX IF NOT EXISTS idx_cs_jobs_profile_cat ON content_strategy_jobs(profile, category, id);
"""

ADDITIVE_COLUMNS: dict[str, str] = {
    "claimed_by": "TEXT NOT NULL DEFAULT ''",
    "next_retry_at": "REAL",
    "session_id": "TEXT NOT NULL DEFAULT ''",
    "character_ref": "TEXT NOT NULL DEFAULT ''",
    "qa_status": "TEXT NOT NULL DEFAULT 'not_started'",
    "qa_notes": "TEXT NOT NULL DEFAULT ''",
    "qa_attempts": "INTEGER NOT NULL DEFAULT 0",
    "max_qa_attempts": "INTEGER NOT NULL DEFAULT 2",
    "video_path": "TEXT NOT NULL DEFAULT ''",
    "publish_status": "TEXT NOT NULL DEFAULT 'not_started'",
    "publish_attempts": "INTEGER NOT NULL DEFAULT 0",
    "publish_key": "TEXT NOT NULL DEFAULT ''",
    "platform_results": "TEXT NOT NULL DEFAULT '{}'",
}


def now_vn(now: datetime | None = None) -> datetime:
    """Always returns an aware datetime in Asia/Ho_Chi_Minh."""
    if now is None:
        return datetime.now(VN_TZ)
    if now.tzinfo is None:
        return now.replace(tzinfo=VN_TZ)
    return now.astimezone(VN_TZ)


def _now_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


def rotation_category(
    day: str | date,
    start_date: str | date,
    rotation: tuple[str, ...] | list[str] = DEFAULT_ROTATION,
) -> str:
    """Deterministic alternating category anchored by `start_date` (restart-safe)."""
    rot = [str(c) for c in rotation if c] or list(DEFAULT_ROTATION)
    d = date.fromisoformat(day) if isinstance(day, str) else day
    s = date.fromisoformat(start_date) if isinstance(start_date, str) else start_date
    idx = (d - s).days % len(rot)
    return rot[idx]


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
    cfg["retry_backoff_seconds"] = max(0, int(raw.get("retry_backoff_seconds") or 300))
    cfg["max_qa_attempts"] = max(1, int(raw.get("max_qa_attempts") or 2))
    if raw.get("rotation_start_date"):
        cfg["rotation_start_date"] = str(raw["rotation_start_date"])
    if isinstance(raw.get("rotation"), list) and raw["rotation"]:
        cfg["rotation"] = [str(c) for c in raw["rotation"]]
    if isinstance(raw.get("daily_window_hours"), list) and len(raw["daily_window_hours"]) == 2:
        cfg["daily_window_hours"] = [int(raw["daily_window_hours"][0]), int(raw["daily_window_hours"][1])]
    if isinstance(raw.get("platforms"), list) and raw["platforms"]:
        cfg["platforms"] = [str(x) for x in raw["platforms"]]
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
    *,
    target_duration_seconds: int = DEFAULT_TARGET_DURATION_SECONDS,
    min_duration_seconds: int | None = None,
    max_duration_seconds: int | None = None,
) -> str:
    """Builds a distinct, category-appropriate video generation prompt reusing the fixed character."""
    dur = max(10, int(target_duration_seconds or DEFAULT_TARGET_DURATION_SECONDS))
    min_d = int(min_duration_seconds) if min_duration_seconds is not None else max(1, dur - 2)
    max_d = int(max_duration_seconds) if max_duration_seconds is not None else (dur + 2)
    word_low = max(20, int(dur * 2.1))
    word_high = max(word_low + 8, int(dur * 2.6))
    t_hook = max(2, round(dur * 4 / 30))
    t_s1 = max(t_hook + 2, round(dur * 14 / 30))
    t_s2 = max(t_s1 + 2, round(dur * 24 / 30))
    header = (
        f"[Content Strategy: {category}] Create 1 NEW short vertical video "
        f"(9:16, 1080x1920, target {dur}s, acceptable {min_d}-{max_d}s) for profile '{profile}' — topic \"{topic_label}\"."
    )
    if category == "life_philosophy":
        body = (
            f"Theme: {theme}\n"
            f"Pacing & narration: ~{word_low}-{word_high} spoken words planned naturally for {dur}s (do NOT stretch shorter clips).\n"
            "Tone: calm, reflective, grounded, authentic storytelling (no generic motivational slogans, no generic motivational quotations, no toxic positivity, no preachy or repetitive clichés).\n"
            "Structure (3 complete scenes + closing beat):\n"
            f"- 0-{t_hook}s hook: relatable real-life situation introducing a meaningful question or quiet conflict.\n"
            f"- {t_hook}-{t_s1}s scene 1: everyday moment setting the mood and tension.\n"
            f"- {t_s1}-{t_s2}s scene 2: one concrete action or metaphor illustrating the single clear lesson.\n"
            f"- {t_s2}-{dur}s closing: one thoughtful takeaway line followed by a natural discussion question (no artificial engagement bait).\n"
            "Visuals: calm natural lighting, unhurried pacing, clean readable subtitles synced to speech, soft ambient audio transitions."
        )
    else:
        body = (
            f"Theme: {theme}\n"
            f"Pacing & narration: ~{word_low}-{word_high} spoken words planned naturally for {dur}s (do NOT stretch shorter clips).\n"
            "Tone: encouraging, practical, beginner-friendly, evidence-aware fitness coach.\n"
            "Focus: low-impact, no-equipment, practical home workouts with specific tangible benefits (not generic exercise labels).\n"
            "Safety: NO spot-reduction myths, NO guaranteed rapid weight-loss claims, NO medical advice or unsafe challenges.\n"
            "Structure (3 complete scenes + closing beat):\n"
            f"- 0-{t_hook}s hook: visual movement preview and specific benefit in the first 1-3 seconds.\n"
            f"- {t_hook}-{t_s1}s scene 1: setup posture and slow first reps with clear form cues.\n"
            f"- {t_s1}-{t_s2}s scene 2: breathing reminder and easy beginner regression option.\n"
            f"- {t_s2}-{dur}s closing: one main recap line encouraging sustainable daily consistency with a natural question.\n"
            "Visuals: bright home setting, clear full-body framing, upbeat clean audio transitions, readable subtitles synced to speech."
        )
    parts = [header]
    if character_block.strip():
        parts.append(character_block.strip())
    parts.append(body)
    parts.append(
        f'Output: submit VIDEO: <file.mp4> - <link> and POSTKIT with "topic": "{topic_label}". '
        "Tailor each platform separately (do NOT reuse one identical caption everywhere): "
        'natural searchable YouTube "title" (never a filename slug); concise "tiktok" caption with tight relevant hashtags; '
        'conversational "facebook" caption highlighting relatable benefit; YouTube "description" with clear value + hashtags. '
        "End each caption with 1 natural, conversational closing question or soft CTA inviting genuine discussion (no engagement bait)."
    )
    return "\n\n".join(parts)


class ContentStrategyScheduler:
    """Multi-process-safe, persistent scheduler for 1/day alternating Life Philosophy & Fitness."""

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
            # Set busy_timeout BEFORE journal_mode=WAL to avoid transient locks on fresh DB init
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
            for stmt in [s.strip() for s in SCHEMA_SQL.split(";") if s.strip()]:
                conn.execute(stmt)
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(content_strategy_jobs)").fetchall()}
            for col_name, col_def in ADDITIVE_COLUMNS.items():
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE content_strategy_jobs ADD COLUMN {col_name} {col_def}")

    def get_config(self) -> dict[str, Any]:
        if self._explicit_config is not None:
            return json.loads(json.dumps(self._explicit_config))
        return load_strategy_config(self.config_path)

    def set_enabled(self, enabled: bool) -> dict[str, Any]:
        """Safely toggles global `enabled` flag in explicit config or config_path."""
        if self._explicit_config is not None:
            self._explicit_config["enabled"] = bool(enabled)
            return self.get_config()
        cfg = self.get_config()
        cfg["enabled"] = bool(enabled)
        if self.config_path:
            self.config_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.config_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.config_path)
        return cfg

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
        norm = lambda s: " ".join(str(s or "").lower().split())
        recent = {norm(r["theme"]) for r in rows}
        for offset in range(len(themes)):
            candidate = themes[(seed + offset) % len(themes)]
            if norm(candidate) not in recent:
                return candidate
        return themes[seed % len(themes)]

    def _decode_row(self, row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        d = dict(row)
        try:
            d["platform_results"] = json.loads(d.get("platform_results") or "{}")
        except (TypeError, ValueError):
            d["platform_results"] = {}
        return d

    # ---------- PR 2: Exactly ONE alternating video per calendar day ----------

    def enqueue_rotating_daily_job(
        self,
        profile: str,
        now: datetime | None = None,
        character_block: str = "",
        character_ref: str = "",
    ) -> dict[str, Any] | None:
        """
        Schedules EXACTLY ONE video per calendar day (Asia/Ho_Chi_Minh), alternating deterministically
        between configured rotation categories (`life_philosophy` <-> `fitness`).
        Restart-safe and idempotent: never creates catch-up videos or duplicate daily jobs.
        """
        cfg = self.get_config()
        if not cfg.get("enabled"):
            return None
        cur_dt = now_vn(now)
        win = cfg.get("daily_window_hours") or [6, 22]
        if not (int(win[0]) <= cur_dt.hour < int(win[1])):
            return None
        day = cur_dt.strftime("%Y-%m-%d")
        job_key = f"{profile}:daily:{day}"
        category = rotation_category(day, cfg["rotation_start_date"], cfg.get("rotation") or DEFAULT_ROTATION)
        cat_cfg = (cfg.get("categories") or {}).get(category) or {}
        topic_label = str(cat_cfg.get("topic_label") or category)
        themes = list(cat_cfg.get("seed_themes") or [f"Daily {category} video"])
        pub_key = f"pub:{profile}:{day}:{category}"

        with self._immediate_tx() as conn:
            if conn.execute("SELECT 1 FROM content_strategy_jobs WHERE job_key=?", (job_key,)).fetchone():
                return None
            theme = self._pick_theme(conn, profile, category, themes, cur_dt.toordinal())
            prompt = build_category_prompt(
                profile, category, theme, topic_label, character_block,
                target_duration_seconds=int(cfg.get("target_duration_seconds") or DEFAULT_TARGET_DURATION_SECONDS),
            )
            ts = _now_iso()
            cur = conn.execute(
                """INSERT OR IGNORE INTO content_strategy_jobs(
                       job_key, profile, category, topic_label, day, slot, theme, prompt,
                       status, attempts, max_attempts, character_ref, max_qa_attempts,
                       publish_status, publish_key, platform_results, created_at, updated_at
                   ) VALUES(?, ?, ?, ?, ?, 1, ?, ?, 'pending', 0, ?, ?, ?, 'not_started', ?, '{}', ?, ?)""",
                (
                    job_key, profile, category, topic_label, day, theme, prompt,
                    int(cfg.get("max_attempts") or 3),
                    str(character_ref or character_block)[:500],
                    int(cfg.get("max_qa_attempts") or 2),
                    pub_key, ts, ts,
                ),
            )
            if cur.rowcount == 1:
                return self._decode_row(conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (cur.lastrowid,)).fetchone())
        return None

    # ---------- PR 1 compatibility method ----------

    def enqueue_daily_jobs(
        self,
        profile: str,
        now: datetime | None = None,
        character_block: str = "",
    ) -> list[dict[str, Any]]:
        """PR 1 compatible per-category enqueue (respects category windows & enabled flags)."""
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
                    if conn.execute("SELECT 1 FROM content_strategy_jobs WHERE job_key=?", (job_key,)).fetchone():
                        continue
                    theme = self._pick_theme(conn, profile, category, themes, cur_dt.toordinal() + slot - 1)
                    prompt = build_category_prompt(
                profile, category, theme, topic_label, character_block,
                target_duration_seconds=int(cfg.get("target_duration_seconds") or DEFAULT_TARGET_DURATION_SECONDS),
            )
                    pub_key = f"pub:{profile}:{day}:{category}:{slot}"
                    ts = _now_iso()
                    cur = conn.execute(
                        """INSERT OR IGNORE INTO content_strategy_jobs(
                               job_key, profile, category, topic_label, day, slot, theme, prompt,
                               status, attempts, max_attempts, max_qa_attempts, publish_key, created_at, updated_at
                           ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?)""",
                        (
                            job_key, profile, category, topic_label, day, slot, theme, prompt,
                            int(cfg.get("max_attempts") or 3),
                            int(cfg.get("max_qa_attempts") or 2),
                            pub_key, ts, ts,
                        ),
                    )
                    if cur.rowcount == 1:
                        created_jobs.append(self._decode_row(conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (cur.lastrowid,)).fetchone()))
        return created_jobs

    # ---------- Generation dispatch, recovery & QA ----------

    def recover_interrupted(self, now_ts: float | None = None) -> int:
        """Moves stale `running` jobs to `uncertain` (NEVER blindly back to `pending`)."""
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
                "UPDATE content_strategy_jobs SET status=?, started_at=NULL, next_retry_at=NULL, claimed_by='', updated_at=? WHERE id=?",
                (next_status, _now_iso(), job_id),
            )
            return self._decode_row(conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone())

    def retry_failed_generation(self, job_id: int) -> dict[str, Any] | None:
        """Explicit admin action: retries ONLY a definitively `failed` generation job."""
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone()
            if not row or row["status"] != "failed":
                return None
            conn.execute(
                "UPDATE content_strategy_jobs SET status='pending', attempts=0, next_retry_at=NULL, last_error='', updated_at=? WHERE id=?",
                (_now_iso(), job_id),
            )
            return self._decode_row(conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone())

    def dispatch_next(
        self,
        dispatch_fn: Callable[[dict[str, Any]], bool],
        now_ts: float | None = None,
        worker_id: str = "",
    ) -> dict[str, Any] | None:
        """Atomically claims and dispatches at most 1 job across ALL processes (BEGIN IMMEDIATE)."""
        cfg = self.get_config()
        if not cfg.get("enabled"):
            return None
        max_conc = max(1, int(cfg.get("max_concurrent_jobs") or 1))
        backoff = float(cfg.get("retry_backoff_seconds") or 0)
        ts_num = now_ts if now_ts is not None else time.time()
        claim_owner = worker_id or f"pid:{os.getpid()}:thr:{threading.get_ident()}"
        job: dict[str, Any] | None = None

        with self._immediate_tx() as conn:
            if self._count_running(conn) >= max_conc:
                return None
            row = conn.execute(
                """SELECT * FROM content_strategy_jobs
                   WHERE status='pending' AND (next_retry_at IS NULL OR next_retry_at <= ?)
                   ORDER BY id ASC LIMIT 1""",
                (ts_num,),
            ).fetchone()
            if not row:
                return None
            job = self._decode_row(row)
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
                next_retry = None
            elif job["attempts"] >= int(job["max_attempts"]):
                final_status = "failed"
                next_retry = None
            else:
                final_status = "pending"
                next_retry = ts_num + backoff
            conn.execute(
                "UPDATE content_strategy_jobs SET status=?, started_at=NULL, next_retry_at=?, claimed_by='', updated_at=? WHERE id=?",
                (final_status, next_retry, _now_iso(), job["id"]),
            )
        job["status"] = final_status
        job["next_retry_at"] = next_retry
        return job

    def record_generation_result(
        self,
        job_id: int,
        *,
        video_path: str,
        session_id: str = "",
        qa_fn: Callable[[str], tuple[bool, str]] | None = None,
    ) -> dict[str, Any] | None:
        """
        Records generated video and runs QA.
        - QA pass -> status='completed', qa_status='passed' (eligible for publishing).
        - QA fail -> NEVER publishes; triggers bounded regeneration on the SAME daily job
          until `max_qa_attempts` is exhausted, then marks `failed`.
        """
        with self._immediate_tx() as conn:
            existing = conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone()
            if not existing:
                return None
            if str(existing["status"]) in ("cancelled", "uncertain"):
                return self._decode_row(existing)
        if qa_fn is None:
            from .video_qa import validate_video_qa
            qa_checker: Callable[[str], tuple[bool, str]] = validate_video_qa
        else:
            qa_checker = qa_fn
        try:
            qa_ok, qa_note = qa_checker(video_path)
            qa_ok = bool(qa_ok)
        except Exception as exc:
            qa_ok = False
            qa_note = f"qa_exception:{type(exc).__name__}:{exc}"
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                return None
            if str(row["status"]) in ("cancelled", "uncertain"):
                return self._decode_row(row)
            if qa_ok:
                conn.execute(
                    """UPDATE content_strategy_jobs
                       SET status='completed', video_path=?, session_id=?, qa_status='passed',
                           qa_notes=?, qa_attempts=qa_attempts+1, started_at=NULL, claimed_by='', updated_at=?
                       WHERE id=?""",
                    (video_path, session_id, qa_note[:400], _now_iso(), job_id),
                )
            else:
                new_qa = int(row["qa_attempts"]) + 1
                next_status = "pending" if new_qa < int(row["max_qa_attempts"]) else "failed"
                conn.execute(
                    """UPDATE content_strategy_jobs
                       SET status=?, video_path='', session_id=?, qa_status='failed',
                           qa_notes=?, qa_attempts=?, last_error=?, started_at=NULL, claimed_by='', updated_at=?
                       WHERE id=?""",
                    (next_status, session_id, qa_note[:400], new_qa, f"qa_failed: {qa_note}"[:400], _now_iso(), job_id),
                )
            return self._decode_row(conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone())

    # ---------- Separate Publishing Workflow (never regenerates video!) ----------

    def publish_job(
        self,
        job_id: int,
        publish_fn: Callable[[dict[str, Any], str], dict[str, Any]],
        platforms: list[str] | None = None,
    ) -> dict[str, Any] | None:
        """
        Publishes an already-completed, QA-passed video across platforms independently.
        - Blocks if generation not `completed` or `qa_status != 'passed'`.
        - Skips platforms already `published` (duplicate prevention).
        - Refuses blind retry on `publish_uncertain`.
        - On publish failure, keeps generation `completed` so retry NEVER regenerates another video.
        """
        cfg = self.get_config()
        targets = list(platforms or cfg.get("platforms") or ["fanpage", "tiktok", "youtube"])
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                return None
            job = self._decode_row(row)
            if job["status"] != "completed" or job["qa_status"] != "passed" or not job["video_path"]:
                return {**job, "publish_blocked": "qa_or_generation_not_passed"}
            if job["publish_status"] == "published":
                return {**job, "publish_blocked": "already_published"}
            if job["publish_status"] == "publishing":
                return {**job, "publish_blocked": "already_publishing"}
            conn.execute(
                "UPDATE content_strategy_jobs SET publish_status='publishing', publish_attempts=publish_attempts+1, updated_at=? WHERE id=?",
                (_now_iso(), job_id),
            )
            results: dict[str, Any] = dict(job.get("platform_results") or {})

        for plat in targets:
            prev = results.get(plat) or {}
            if prev.get("status") in ("published", "publish_uncertain"):
                continue  # never duplicate a published post or blindly retry an uncertain one
            try:
                res = publish_fn(job, plat)
                st = str(res.get("status") or ("published" if res.get("ok") else "publish_failed"))
                results[plat] = {
                    "status": st,
                    "id": str(res.get("id") or ""),
                    "url": str(res.get("url") or ""),
                    "error": str(res.get("error") or ""),
                }
            except Exception as exc:
                results[plat] = {
                    "status": "publish_uncertain",
                    "id": "",
                    "url": "",
                    "error": str(exc)[:300],
                }

        statuses = [results.get(p, {}).get("status", "not_started") for p in targets]
        if all(s == "published" for s in statuses):
            agg_status = "published"
        elif any(s == "publish_uncertain" for s in statuses):
            agg_status = "publish_uncertain"
        else:
            agg_status = "publish_failed"

        with self._immediate_tx() as conn:
            conn.execute(
                "UPDATE content_strategy_jobs SET publish_status=?, platform_results=?, updated_at=? WHERE id=?",
                (agg_status, json.dumps(results, ensure_ascii=False), _now_iso(), job_id),
            )
            return self._decode_row(conn.execute("SELECT * FROM content_strategy_jobs WHERE id=?", (job_id,)).fetchone())

    # ---------- Queries ----------

    def get_today_job(self, profile: str, now: datetime | None = None) -> dict[str, Any] | None:
        day = now_vn(now).strftime("%Y-%m-%d")
        with self._immediate_tx() as conn:
            row = conn.execute(
                "SELECT * FROM content_strategy_jobs WHERE profile=? AND day=? ORDER BY id DESC LIMIT 1",
                (profile, day),
            ).fetchone()
        return self._decode_row(row) if row else None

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
        return [self._decode_row(r) for r in rows]
