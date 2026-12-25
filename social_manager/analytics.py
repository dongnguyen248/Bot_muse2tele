# -*- coding: utf-8 -*-
"""
Analytics & Daily Channel Management Report for Bot_muse2tele.

Design guarantees:
- Disabled by default (`enabled: False`); importing starts ZERO background workers or network calls.
- Reuses existing `social_manager.db` (SQLite WAL mode) with strictly additive, idempotent tables.
- Reuses existing `social_post/data/stats/*.jsonl` snapshots, `content_strategy_jobs`, and
  `PLATFORM_CAPABILITIES` — never fabricates missing metrics.
- Stores unavailable metrics as SQL NULL (Python None), NEVER 0.
- Enforces explicit `metric_window` semantics: `lifetime`, `24h`, `7d`, `28d`, `30d`, `recent_posts`.
- Prevents duplicate daily reports via `UNIQUE(report_date, timezone, version)`.
- Isolates per-platform collection errors so a Facebook auth failure never stops TikTok/YouTube.
- Never logs cookies, tokens, passwords, or private credentials.
"""

from __future__ import annotations

import html
import json
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from .policy_engine import PLATFORM_CAPABILITIES

DEFAULT_TZ = "Asia/Ho_Chi_Minh"
DEFAULT_REPORT_TIME = "20:00"
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"
ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_SOCIAL_DATA = ROOT_DIR / "social_post" / "data"

VALID_WINDOWS = ("lifetime", "24h", "7d", "28d", "30d", "recent_posts")
WINDOW_HOURS: dict[str, int] = {"24h": 24, "7d": 7 * 24, "28d": 28 * 24, "30d": 30 * 24}

# Explicit AI action state-machine transitions (M5)
ACTION_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "planned": frozenset({"executed", "failed", "cancelled"}),
    "executed": frozenset({"verified", "failed"}),
    "failed": frozenset({"planned"}),  # explicit retry only
    "verified": frozenset(),
    "cancelled": frozenset(),
}

ANALYTICS_DEFAULT_CONFIG: dict[str, Any] = {
    "enabled": False,
    "timezone": DEFAULT_TZ,
    "report_time": DEFAULT_REPORT_TIME,
    "min_sample_size": 5,
    "low_engagement_threshold_pct": 2.0,
    "zero_view_alert_hours": 6,
}

ANALYTICS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS daily_channel_reports (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    report_date TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'Asia/Ho_Chi_Minh',
    version INTEGER NOT NULL DEFAULT 1,
    generated_at TEXT NOT NULL,
    overall_status TEXT NOT NULL DEFAULT 'Healthy',
    summary_json TEXT NOT NULL DEFAULT '{}',
    platform_status_json TEXT NOT NULL DEFAULT '{}',
    ai_analysis_json TEXT NOT NULL DEFAULT '[]',
    ai_recommendations_json TEXT NOT NULL DEFAULT '[]',
    unresolved_issues_json TEXT NOT NULL DEFAULT '[]',
    owner_attention_json TEXT NOT NULL DEFAULT '[]',
    report_html TEXT NOT NULL DEFAULT '',
    UNIQUE(report_date, timezone, version)
);
CREATE INDEX IF NOT EXISTS idx_daily_reports_date ON daily_channel_reports(report_date DESC, version DESC);

CREATE TABLE IF NOT EXISTS platform_metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL,
    platform TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    account_name TEXT NOT NULL DEFAULT '',
    metric_window TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    collection_status TEXT NOT NULL DEFAULT 'ok',
    source TEXT NOT NULL DEFAULT 'stats_py_jsonl',
    followers INTEGER,
    total_views INTEGER,
    likes INTEGER,
    comments INTEGER,
    shares INTEGER,
    watch_hours REAL,
    engagement_rate REAL,
    posts_count INTEGER,
    error_message TEXT NOT NULL DEFAULT '',
    raw_meta_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_platform_metrics_lookup
    ON platform_metrics(platform, metric_window, collected_at DESC);

CREATE TABLE IF NOT EXISTS platform_metrics_duplicates_archive (
    archive_id INTEGER PRIMARY KEY AUTOINCREMENT,
    original_id INTEGER,
    archived_at TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT 'dedup_migration_m1',
    profile TEXT NOT NULL,
    platform TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    account_name TEXT NOT NULL DEFAULT '',
    metric_window TEXT NOT NULL,
    collected_at TEXT NOT NULL,
    collection_status TEXT NOT NULL DEFAULT 'ok',
    source TEXT NOT NULL DEFAULT 'stats_py_jsonl',
    followers INTEGER,
    total_views INTEGER,
    likes INTEGER,
    comments INTEGER,
    shares INTEGER,
    watch_hours REAL,
    engagement_rate REAL,
    posts_count INTEGER,
    error_message TEXT NOT NULL DEFAULT '',
    raw_meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS video_performance (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    internal_video_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    platform_video_id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT 'unknown',
    published_at TEXT NOT NULL DEFAULT '',
    video_url TEXT NOT NULL DEFAULT '',
    views INTEGER,
    likes INTEGER,
    comments INTEGER,
    shares INTEGER,
    watch_hours REAL,
    retention_pct REAL,
    last_collected_at TEXT NOT NULL,
    UNIQUE(internal_video_id, platform, platform_video_id)
);
CREATE INDEX IF NOT EXISTS idx_video_perf_platform ON video_performance(platform, last_collected_at DESC);
CREATE INDEX IF NOT EXISTS idx_video_perf_category ON video_performance(category, platform);

CREATE TABLE IF NOT EXISTS ai_insights (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    insight_key TEXT NOT NULL UNIQUE,
    insight_type TEXT NOT NULL,
    observation TEXT NOT NULL,
    supporting_data_json TEXT NOT NULL DEFAULT '{}',
    confidence TEXT NOT NULL DEFAULT 'low',
    is_hypothesis INTEGER NOT NULL DEFAULT 0,
    recommendation TEXT NOT NULL DEFAULT '',
    expected_outcome TEXT NOT NULL DEFAULT '',
    measurement_method TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ai_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action_key TEXT NOT NULL UNIQUE,
    action_type TEXT NOT NULL,
    insight_id INTEGER,
    target_platform TEXT NOT NULL DEFAULT '',
    target_video_id TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    requires_approval INTEGER NOT NULL DEFAULT 0,
    execution_status TEXT NOT NULL DEFAULT 'planned',
    execution_result TEXT NOT NULL DEFAULT '',
    error_info TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    executed_at TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(insight_id) REFERENCES ai_insights(id)
);
CREATE INDEX IF NOT EXISTS idx_ai_actions_status ON ai_actions(execution_status, id DESC);

CREATE TABLE IF NOT EXISTS ai_experiments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    hypothesis TEXT NOT NULL,
    variable TEXT NOT NULL,
    baseline_metrics_json TEXT NOT NULL DEFAULT '{}',
    test_metrics_json TEXT NOT NULL DEFAULT '{}',
    measurement_period TEXT NOT NULL DEFAULT '7d',
    sample_size INTEGER NOT NULL DEFAULT 0,
    min_sample_size INTEGER NOT NULL DEFAULT 5,
    result TEXT NOT NULL DEFAULT 'pending',
    conclusion TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'running',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def now_in_tz(tz_name: str = DEFAULT_TZ, now: datetime | None = None) -> datetime:
    tz = ZoneInfo(tz_name)
    if now is None:
        return datetime.now(tz)
    if now.tzinfo is None:
        return now.replace(tzinfo=tz)
    return now.astimezone(tz)


def load_analytics_config(path: Path | str | None = None) -> dict[str, Any]:
    cfg = dict(ANALYTICS_DEFAULT_CONFIG)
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
    if raw.get("timezone"):
        ZoneInfo(str(raw["timezone"]))  # validate timezone
        cfg["timezone"] = str(raw["timezone"])
    if raw.get("report_time"):
        cfg["report_time"] = str(raw["report_time"])
    cfg["min_sample_size"] = max(2, int(raw.get("min_sample_size") or 5))
    cfg["low_engagement_threshold_pct"] = float(raw.get("low_engagement_threshold_pct") or 2.0)
    cfg["zero_view_alert_hours"] = max(1, int(raw.get("zero_view_alert_hours") or 6))
    return cfg


def diagnose_facebook_auth(
    error_message: str = "",
    *,
    url: str = "",
    body_text: str = "",
    has_c_user: bool | None = None,
    has_graph_token: bool = False,
) -> dict[str, Any]:
    """
    Classifies Facebook / Business Suite authentication failures safely.
    Never accepts or returns cookie values, tokens, or passwords.

    Precedence (M3):
    1. `checkpoint_required` — checked FIRST so a checkpoint URL containing `login` is never
       misclassified as ordinary session expiration.
    2. `blank_or_timeout` — empty/unloaded page or DOM timeout is NOT confirmed auth expiry.
    3. `session_expired` — explicit missing `c_user`, login redirect, or upstream login error.
    4. `unknown_error` — any other non-empty error.
    5. `ok` — no error detected.

    Upstream limitation (`social_post/stats.py:399-400`):
    `fanpage_stats()` currently raises `"chua dang nhap Facebook / Business Suite"` when EITHER
    `"login" in fb.url()` OR `not body`. Until `stats.py` separates those two errors upstream,
    blank-page crashes that emit that exact string cannot be distinguished from session expiry
    from `error_message` alone.
    """
    err = (error_message or "").lower()
    u = (url or "").lower()
    b = (body_text or "").lower()

    if (
        "/checkpoint" in u
        or "checkpoint" in err
        or "xac minh" in err
        or "xác minh" in err
        or "confirm you're a human" in b
        or "confirm that you're a human" in b
    ):
        return {
            "status": "checkpoint_required",
            "severity": "Critical",
            "requires_owner_action": True,
            "summary": "Facebook requested manual identity verification (checkpoint). Stop automatic retries.",
            "recovery_steps": "Stop automated retries, open FoxProfile manually, and complete verification.",
            "official_api_alternative": "Do not bypass checkpoints; resume only after manual verification completes.",
        }
    if (
        "khong doc duoc bang" in err
        or "timeout" in err
        or "timed out" in err
        or (not err and not b)
        or (not err and "empty" in b)
    ):
        return {
            "status": "blank_or_timeout",
            "severity": "Medium",
            "requires_owner_action": False,
            "summary": "Business Suite returned an empty/unloaded page or timeout (not confirmed auth expiry).",
            "recovery_steps": "Verify session on next scheduled run; check FoxProfile screenshot in logs.",
            "official_api_alternative": "FB_PAGE_ACCESS_TOKEN avoids Business Suite DOM instability.",
        }
    if has_c_user is False or "chua dang nhap" in err or "login" in u:
        return {
            "status": "session_expired",
            "severity": "High",
            "requires_owner_action": True,
            "summary": "Facebook / Business Suite session expired or not logged in.",
            "recovery_steps": (
                "Open the FoxProfile browser for this profile, sign in to Facebook & Meta Business Suite manually, "
                "or configure FB_PAGE_ACCESS_TOKEN for official Graph API insights."
            ),
            "official_api_alternative": (
                "FB_PAGE_ACCESS_TOKEN configured (Graph API available for Page insights/comments)."
                if has_graph_token
                else "Set FB_PAGE_ACCESS_TOKEN (pages_read_engagement, read_insights) to reduce browser session dependency."
            ),
        }
    if error_message:
        return {
            "status": "unknown_error",
            "severity": "Medium",
            "requires_owner_action": True,
            "summary": f"Facebook analytics error: {error_message[:180]}",
            "recovery_steps": "Inspect the latest FoxProfile screenshot and verify Business Suite access manually.",
            "official_api_alternative": "Use official Facebook Graph API when Page token is available.",
        }
    return {
        "status": "ok",
        "severity": "Info",
        "requires_owner_action": False,
        "summary": "Facebook / Business Suite analytics collection succeeded.",
        "recovery_steps": "",
        "official_api_alternative": "",
    }


def _safe_int(value: Any) -> int | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            return int(round(float(value)))
        except (TypeError, ValueError):
            return None


def _safe_float(value: Any) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _fmt(n: int | float | None) -> str:
    if n is None:
        return "N/A"
    if isinstance(n, float) and not n.is_integer():
        return f"{n:.1f}"
    v = int(n)
    if abs(v) >= 1_000_000:
        return f"{v / 1e6:.1f}M"
    if abs(v) >= 10_000:
        return f"{v / 1e3:.1f}K"
    return f"{v:,}"


def _esc(s: Any) -> str:
    return html.escape(str(s or ""), quote=False)


def _normalize_platform(name: str) -> str:
    p = (name or "").strip().lower()
    if p in ("fb", "facebook", "fanpage"):
        return "fanpage"
    return p


class AnalyticsStore:
    """Thread-safe and multi-process-safe SQLite WAL analytics store (shares social_manager.db)."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=20.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            # Set busy_timeout BEFORE journal_mode=WAL to prevent fresh-DB init races
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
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
        with self._tx() as conn:
            for stmt in [s.strip() for s in ANALYTICS_SCHEMA_SQL.split(";") if s.strip()]:
                conn.execute(stmt)
            self._migrate_dedup_platform_metrics(conn)

    def _migrate_dedup_platform_metrics(self, conn: sqlite3.Connection) -> None:
        """
        Safely deduplicates any pre-existing `platform_metrics` rows sharing the natural key
        (archiving superseded rows instead of deleting them) and adds the UNIQUE index (M1).
        """
        has_idx = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_platform_metrics_natural'"
        ).fetchone()
        if has_idx:
            return
        dup_groups = conn.execute(
            """SELECT profile, platform, account_id, metric_window, collected_at, source, MAX(id) AS keep_id
               FROM platform_metrics
               GROUP BY profile, platform, account_id, metric_window, collected_at, source
               HAVING COUNT(*) > 1"""
        ).fetchall()
        ts = now_in_tz().isoformat(timespec="seconds")
        for g in dup_groups:
            conn.execute(
                """INSERT INTO platform_metrics_duplicates_archive(
                       original_id, archived_at, reason, profile, platform, account_id, account_name,
                       metric_window, collected_at, collection_status, source, followers, total_views,
                       likes, comments, shares, watch_hours, engagement_rate, posts_count,
                       error_message, raw_meta_json
                   )
                   SELECT id, ?, 'dedup_migration_m1', profile, platform, account_id, account_name,
                          metric_window, collected_at, collection_status, source, followers, total_views,
                          likes, comments, shares, watch_hours, engagement_rate, posts_count,
                          error_message, raw_meta_json
                   FROM platform_metrics
                   WHERE profile=? AND platform=? AND account_id=? AND metric_window=?
                     AND collected_at=? AND source=? AND id != ?""",
                (
                    ts, g["profile"], g["platform"], g["account_id"], g["metric_window"],
                    g["collected_at"], g["source"], g["keep_id"],
                ),
            )
            conn.execute(
                """DELETE FROM platform_metrics
                   WHERE profile=? AND platform=? AND account_id=? AND metric_window=?
                     AND collected_at=? AND source=? AND id != ?""",
                (
                    g["profile"], g["platform"], g["account_id"], g["metric_window"],
                    g["collected_at"], g["source"], g["keep_id"],
                ),
            )
        conn.execute(
            """CREATE UNIQUE INDEX IF NOT EXISTS idx_platform_metrics_natural
               ON platform_metrics(profile, platform, account_id, metric_window, collected_at, source)"""
        )

    # ---------- Platform metrics ----------

    def record_platform_metric(
        self,
        *,
        profile: str,
        platform: str,
        metric_window: str,
        collected_at: str,
        collection_status: str = "ok",
        account_id: str = "",
        account_name: str = "",
        source: str = "stats_py_jsonl",
        followers: int | None = None,
        total_views: int | None = None,
        likes: int | None = None,
        comments: int | None = None,
        shares: int | None = None,
        watch_hours: float | None = None,
        engagement_rate: float | None = None,
        posts_count: int | None = None,
        error_message: str = "",
        raw_meta: dict[str, Any] | None = None,
    ) -> int:
        if metric_window not in VALID_WINDOWS:
            raise ValueError(f"Invalid metric_window '{metric_window}'. Must be one of {VALID_WINDOWS}")
        plat = _normalize_platform(platform)
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO platform_metrics(
                       profile, platform, account_id, account_name, metric_window,
                       collected_at, collection_status, source,
                       followers, total_views, likes, comments, shares,
                       watch_hours, engagement_rate, posts_count, error_message, raw_meta_json
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(profile, platform, account_id, metric_window, collected_at, source) DO UPDATE SET
                       account_name = CASE WHEN excluded.account_name != '' THEN excluded.account_name ELSE platform_metrics.account_name END,
                       collection_status = excluded.collection_status,
                       followers = COALESCE(excluded.followers, platform_metrics.followers),
                       total_views = COALESCE(excluded.total_views, platform_metrics.total_views),
                       likes = COALESCE(excluded.likes, platform_metrics.likes),
                       comments = COALESCE(excluded.comments, platform_metrics.comments),
                       shares = COALESCE(excluded.shares, platform_metrics.shares),
                       watch_hours = COALESCE(excluded.watch_hours, platform_metrics.watch_hours),
                       engagement_rate = COALESCE(excluded.engagement_rate, platform_metrics.engagement_rate),
                       posts_count = COALESCE(excluded.posts_count, platform_metrics.posts_count),
                       error_message = CASE WHEN excluded.error_message != '' THEN excluded.error_message ELSE platform_metrics.error_message END,
                       raw_meta_json = CASE WHEN excluded.raw_meta_json != '{}' THEN excluded.raw_meta_json ELSE platform_metrics.raw_meta_json END""",
                (
                    profile, plat, account_id, account_name, metric_window,
                    collected_at, collection_status, source,
                    _safe_int(followers), _safe_int(total_views), _safe_int(likes),
                    _safe_int(comments), _safe_int(shares), _safe_float(watch_hours),
                    _safe_float(engagement_rate), _safe_int(posts_count),
                    str(error_message or "")[:500],
                    json.dumps(raw_meta or {}, ensure_ascii=False),
                ),
            )
            row = conn.execute(
                """SELECT id FROM platform_metrics
                   WHERE profile=? AND platform=? AND account_id=? AND metric_window=?
                     AND collected_at=? AND source=?""",
                (profile, plat, account_id, metric_window, collected_at, source),
            ).fetchone()
            return int(row["id"])

    def list_platform_metrics(
        self,
        platform: str = "",
        metric_window: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses, params = [], []
        if platform:
            clauses.append("platform = ?")
            params.append(_normalize_platform(platform))
        if metric_window:
            clauses.append("metric_window = ?")
            params.append(metric_window)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._tx() as conn:
            rows = conn.execute(
                f"SELECT * FROM platform_metrics {where} ORDER BY collected_at DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------- Video performance ----------

    def upsert_video_performance(
        self,
        *,
        internal_video_id: str,
        platform: str,
        platform_video_id: str,
        last_collected_at: str,
        title: str = "",
        category: str = "unknown",
        published_at: str = "",
        video_url: str = "",
        views: int | None = None,
        likes: int | None = None,
        comments: int | None = None,
        shares: int | None = None,
        watch_hours: float | None = None,
        retention_pct: float | None = None,
    ) -> int:
        """
        Preserves historical non-null metric values when a later scrape omits them (COALESCE).
        """
        plat = _normalize_platform(platform)
        cat = (category or "unknown").strip().lower()
        with self._tx() as conn:
            conn.execute(
                """INSERT INTO video_performance(
                       internal_video_id, platform, platform_video_id, title, category,
                       published_at, video_url, views, likes, comments, shares,
                       watch_hours, retention_pct, last_collected_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(internal_video_id, platform, platform_video_id) DO UPDATE SET
                       title = CASE WHEN excluded.title != '' THEN excluded.title ELSE video_performance.title END,
                       category = CASE WHEN excluded.category != 'unknown' THEN excluded.category ELSE video_performance.category END,
                       published_at = CASE WHEN excluded.published_at != '' THEN excluded.published_at ELSE video_performance.published_at END,
                       video_url = CASE WHEN excluded.video_url != '' THEN excluded.video_url ELSE video_performance.video_url END,
                       views = COALESCE(excluded.views, video_performance.views),
                       likes = COALESCE(excluded.likes, video_performance.likes),
                       comments = COALESCE(excluded.comments, video_performance.comments),
                       shares = COALESCE(excluded.shares, video_performance.shares),
                       watch_hours = COALESCE(excluded.watch_hours, video_performance.watch_hours),
                       retention_pct = COALESCE(excluded.retention_pct, video_performance.retention_pct),
                       last_collected_at = excluded.last_collected_at""",
                (
                    internal_video_id, plat, platform_video_id, title[:200], cat,
                    published_at, video_url,
                    _safe_int(views), _safe_int(likes), _safe_int(comments),
                    _safe_int(shares), _safe_float(watch_hours), _safe_float(retention_pct),
                    last_collected_at,
                ),
            )
            row = conn.execute(
                "SELECT id FROM video_performance WHERE internal_video_id=? AND platform=? AND platform_video_id=?",
                (internal_video_id, plat, platform_video_id),
            ).fetchone()
            return int(row["id"])

    def list_videos(self, platform: str = "", category: str = "", limit: int = 50) -> list[dict[str, Any]]:
        clauses, params = [], []
        if platform:
            clauses.append("platform = ?")
            params.append(_normalize_platform(platform))
        if category:
            clauses.append("category = ?")
            params.append(category.strip().lower())
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._tx() as conn:
            rows = conn.execute(
                f"SELECT * FROM video_performance {where} ORDER BY COALESCE(views, -1) DESC, id DESC LIMIT ?",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    # ---------- Daily reports (duplicate prevention + explicit versioning) ----------

    def save_daily_report(
        self,
        *,
        report_date: str,
        timezone_name: str = DEFAULT_TZ,
        overall_status: str,
        summary: dict[str, Any],
        platform_status: dict[str, Any],
        ai_analysis: list[dict[str, Any]],
        ai_recommendations: list[str],
        unresolved_issues: list[dict[str, Any]],
        owner_attention: list[str],
        report_html: str,
        allow_new_version: bool = False,
        generated_at: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """
        Saves a daily report atomically.
        - When `allow_new_version=False`, returns existing report for `(report_date, timezone)` with `created=False`.
        - When `allow_new_version=True`, inserts `version = max(version) + 1`.
        """
        gen_ts = generated_at or now_in_tz(timezone_name).isoformat(timespec="seconds")
        with self._tx() as conn:
            existing = conn.execute(
                "SELECT * FROM daily_channel_reports WHERE report_date=? AND timezone=? ORDER BY version DESC LIMIT 1",
                (report_date, timezone_name),
            ).fetchone()
            if existing and not allow_new_version:
                return self._decode_report(existing), False
            version = (int(existing["version"]) + 1) if (existing and allow_new_version) else 1
            cur = conn.execute(
                """INSERT INTO daily_channel_reports(
                       report_date, timezone, version, generated_at, overall_status,
                       summary_json, platform_status_json, ai_analysis_json,
                       ai_recommendations_json, unresolved_issues_json, owner_attention_json, report_html
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    report_date, timezone_name, version, gen_ts, overall_status,
                    json.dumps(summary, ensure_ascii=False),
                    json.dumps(platform_status, ensure_ascii=False),
                    json.dumps(ai_analysis, ensure_ascii=False),
                    json.dumps(ai_recommendations, ensure_ascii=False),
                    json.dumps(unresolved_issues, ensure_ascii=False),
                    json.dumps(owner_attention, ensure_ascii=False),
                    report_html,
                ),
            )
            row = conn.execute("SELECT * FROM daily_channel_reports WHERE id=?", (cur.lastrowid,)).fetchone()
            return self._decode_report(row), True

    def get_latest_daily_report(self) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM daily_channel_reports ORDER BY report_date DESC, version DESC, id DESC LIMIT 1"
            ).fetchone()
        return self._decode_report(row) if row else None

    def _decode_report(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for col in ("summary_json", "platform_status_json", "ai_analysis_json",
                    "ai_recommendations_json", "unresolved_issues_json", "owner_attention_json"):
            key = col[:-5]
            try:
                d[key] = json.loads(d.pop(col) or "{}")
            except (TypeError, ValueError):
                d[key] = [] if key in ("ai_analysis", "ai_recommendations", "unresolved_issues", "owner_attention") else {}
        return d

    # ---------- AI Insights ----------

    def record_insight(
        self,
        *,
        insight_key: str,
        insight_type: str,
        observation: str,
        supporting_data: dict[str, Any],
        confidence: str = "low",
        is_hypothesis: bool = False,
        recommendation: str = "",
        expected_outcome: str = "",
        measurement_method: str = "",
        created_at: str = "",
    ) -> tuple[int, bool]:
        ts = created_at or now_in_tz().isoformat(timespec="seconds")
        with self._tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO ai_insights(
                       insight_key, insight_type, observation, supporting_data_json,
                       confidence, is_hypothesis, recommendation, expected_outcome,
                       measurement_method, status, created_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?)""",
                (
                    insight_key, insight_type, observation,
                    json.dumps(supporting_data, ensure_ascii=False),
                    confidence, 1 if is_hypothesis else 0,
                    recommendation, expected_outcome, measurement_method, ts,
                ),
            )
            if cur.rowcount == 1:
                return int(cur.lastrowid), True
            row = conn.execute("SELECT id FROM ai_insights WHERE insight_key=?", (insight_key,)).fetchone()
            return int(row["id"]), False

    def list_insights(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM ai_insights ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["is_hypothesis"] = bool(d["is_hypothesis"])
            try:
                d["supporting_data"] = json.loads(d.pop("supporting_data_json") or "{}")
            except (TypeError, ValueError):
                d["supporting_data"] = {}
            out.append(d)
        return out

    # ---------- AI Actions ----------

    def record_action(
        self,
        *,
        action_key: str,
        action_type: str,
        description: str,
        reason: str = "",
        insight_id: int | None = None,
        target_platform: str = "",
        target_video_id: str = "",
        requires_approval: bool = False,
        execution_status: str = "planned",
        execution_result: str = "",
        error_info: str = "",
        created_at: str = "",
    ) -> tuple[int, bool]:
        ts = created_at or now_in_tz().isoformat(timespec="seconds")
        with self._tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO ai_actions(
                       action_key, action_type, insight_id, target_platform, target_video_id,
                       description, reason, requires_approval, execution_status,
                       execution_result, error_info, created_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    action_key, action_type, insight_id, target_platform, target_video_id,
                    description, reason, 1 if requires_approval else 0,
                    execution_status, execution_result, error_info, ts,
                ),
            )
            if cur.rowcount == 1:
                return int(cur.lastrowid), True
            row = conn.execute("SELECT id FROM ai_actions WHERE action_key=?", (action_key,)).fetchone()
            return int(row["id"]), False

    def update_action_status(
        self,
        action_id: int,
        execution_status: str,
        execution_result: str = "",
        error_info: str = "",
    ) -> dict[str, Any] | None:
        """
        Transaction-safe forward state machine (M5):
        - Allowed transitions: `planned -> executed|failed|cancelled`,
          `executed -> verified|failed`, `failed -> planned` (explicit retry).
        - Terminal states (`verified`, `cancelled`) reject all further transitions.
        - Transitioning to `verified` REQUIRES non-empty `execution_result` evidence.
        """
        next_st = (execution_status or "").strip().lower()
        if next_st not in ACTION_ALLOWED_TRANSITIONS:
            raise ValueError(f"Unknown action status '{execution_status}'.")
        evidence = str(execution_result or "").strip()
        if next_st == "verified" and not evidence:
            raise ValueError("Verification evidence (execution_result) is required to mark an action as verified.")
        ts = now_in_tz().isoformat(timespec="seconds")
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM ai_actions WHERE id=?", (action_id,)).fetchone()
            if not row:
                return None
            cur_st = str(row["execution_status"])
            allowed = ACTION_ALLOWED_TRANSITIONS.get(cur_st, frozenset())
            if next_st not in allowed:
                raise ValueError(
                    f"Invalid action state transition: '{cur_st}' -> '{next_st}'. "
                    f"Allowed from '{cur_st}': {sorted(allowed) or 'none (terminal)'}."
                )
            conn.execute(
                """UPDATE ai_actions
                   SET execution_status=?, execution_result=?, error_info=?,
                       executed_at=CASE WHEN ? IN ('executed','failed','verified') THEN ? ELSE executed_at END
                   WHERE id=?""",
                (next_st, evidence[:500], str(error_info or "")[:500], next_st, ts, action_id),
            )
            updated = conn.execute("SELECT * FROM ai_actions WHERE id=?", (action_id,)).fetchone()
        return dict(updated) if updated else None

    def list_actions(self, status: str = "", limit: int = 30) -> list[dict[str, Any]]:
        with self._tx() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM ai_actions WHERE execution_status=? ORDER BY id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM ai_actions ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["requires_approval"] = bool(d["requires_approval"])
            out.append(d)
        return out

    # ---------- AI Experiments ----------

    def create_experiment(
        self,
        *,
        name: str,
        hypothesis: str,
        variable: str,
        baseline_metrics: dict[str, Any],
        measurement_period: str = "7d",
        min_sample_size: int = 5,
    ) -> tuple[int, bool]:
        ts = now_in_tz().isoformat(timespec="seconds")
        with self._tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO ai_experiments(
                       name, hypothesis, variable, baseline_metrics_json,
                       test_metrics_json, measurement_period, sample_size,
                       min_sample_size, result, conclusion, status, created_at, updated_at
                   ) VALUES(?, ?, ?, ?, '{}', ?, 0, ?, 'pending', '', 'running', ?, ?)""",
                (
                    name, hypothesis, variable,
                    json.dumps(baseline_metrics, ensure_ascii=False),
                    measurement_period, max(2, int(min_sample_size)), ts, ts,
                ),
            )
            if cur.rowcount == 1:
                return int(cur.lastrowid), True
            row = conn.execute("SELECT id FROM ai_experiments WHERE name=?", (name,)).fetchone()
            return int(row["id"]), False

    def evaluate_experiment(
        self,
        experiment_id: int,
        *,
        test_metrics: dict[str, Any],
        sample_size: int,
        metric_key: str = "avg_views",
    ) -> dict[str, Any] | None:
        """
        Refuses to declare success/failure when `sample_size < min_sample_size` (`insufficient_data`).
        """
        ts = now_in_tz().isoformat(timespec="seconds")
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM ai_experiments WHERE id=?", (experiment_id,)).fetchone()
            if not row:
                return None
            base = json.loads(row["baseline_metrics_json"] or "{}")
            min_n = int(row["min_sample_size"])
            if sample_size < min_n:
                result = "insufficient_data"
                conclusion = f"Only {sample_size}/{min_n} samples collected; cannot draw a valid conclusion yet."
                status = "running"
            else:
                b_val = _safe_float(base.get(metric_key))
                t_val = _safe_float(test_metrics.get(metric_key))
                if b_val is None or t_val is None:
                    result = "insufficient_data"
                    conclusion = f"Missing '{metric_key}' in baseline or test metrics."
                    status = "running"
                elif t_val > b_val * 1.05:
                    result = "positive"
                    pct = ((t_val - b_val) / b_val * 100.0) if b_val > 0 else 100.0
                    conclusion = f"{metric_key} improved from {b_val:.1f} to {t_val:.1f} (+{pct:.1f}%) over n={sample_size}."
                    status = "completed"
                elif t_val < b_val * 0.95:
                    result = "negative"
                    pct = ((t_val - b_val) / b_val * 100.0) if b_val > 0 else -100.0
                    conclusion = f"{metric_key} declined from {b_val:.1f} to {t_val:.1f} ({pct:.1f}%) over n={sample_size}."
                    status = "completed"
                else:
                    result = "neutral"
                    conclusion = f"{metric_key} stayed within ±5% ({b_val:.1f} vs {t_val:.1f}) over n={sample_size}."
                    status = "completed"
            conn.execute(
                """UPDATE ai_experiments
                   SET test_metrics_json=?, sample_size=?, result=?, conclusion=?, status=?, updated_at=?
                   WHERE id=?""",
                (json.dumps(test_metrics, ensure_ascii=False), int(sample_size), result, conclusion, status, ts, experiment_id),
            )
            updated = conn.execute("SELECT * FROM ai_experiments WHERE id=?", (experiment_id,)).fetchone()
        return self._decode_experiment(updated)

    def list_experiments(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM ai_experiments ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._decode_experiment(r) for r in rows]

    def _decode_experiment(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        for col in ("baseline_metrics_json", "test_metrics_json"):
            try:
                d[col[:-5]] = json.loads(d.pop(col) or "{}")
            except (TypeError, ValueError):
                d[col[:-5]] = {}
        return d


class AnalyticsService:
    """
    Coordinates ingestion of real stats.py snapshots, period-over-period analysis,
    fact-vs-hypothesis AI insights, action tracking, and 8-section Telegram Daily Report.
    """

    def __init__(
        self,
        db_path: Path | str | None = None,
        social_data_dir: Path | str | None = None,
        config_path: Path | str | None = None,
        config: dict[str, Any] | None = None,
    ) -> None:
        self.store = AnalyticsStore(db_path)
        self.social_data_dir = Path(social_data_dir) if social_data_dir else DEFAULT_SOCIAL_DATA
        self.config = config if config is not None else load_analytics_config(config_path)

    # ---------- Ingestion ----------

    def ingest_snapshot(
        self,
        snap: dict[str, Any],
        *,
        video_categories: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """
        Ingests one snapshot dict (matching `social_post/stats.py` output schema).
        Isolates errors per platform and preserves NULL for unavailable metrics.
        """
        profile = str(snap.get("profile") or "unknown")
        collected_at = str(snap.get("at") or now_in_tz(self.config["timezone"]).isoformat(timespec="seconds"))
        cats = video_categories or {}
        metrics_saved = 0
        videos_saved = 0
        errors: list[dict[str, Any]] = []

        for pl in snap.get("platforms") or []:
            plat = _normalize_platform(str(pl.get("platform") or ""))
            account_id = str(pl.get("account") or "")
            account_name = str(pl.get("name") or account_id)

            if pl.get("error"):
                err_msg = str(pl["error"])
                diag = diagnose_facebook_auth(err_msg) if plat == "fanpage" else None
                self.store.record_platform_metric(
                    profile=profile,
                    platform=plat,
                    account_id=account_id,
                    account_name=account_name,
                    metric_window="recent_posts",
                    collected_at=collected_at,
                    collection_status=diag["status"] if diag else "error",
                    error_message=err_msg,
                    raw_meta={"diagnosis": diag} if diag else {},
                )
                metrics_saved += 1
                errors.append({"platform": plat, "error": err_msg, "diagnosis": diag})
                continue

            posts = pl.get("posts") or []
            views_list = [_safe_int(p.get("views")) for p in posts if _safe_int(p.get("views")) is not None]
            likes_list = [_safe_int(p.get("likes")) for p in posts if _safe_int(p.get("likes")) is not None]
            comments_list = [_safe_int(p.get("comments")) for p in posts if _safe_int(p.get("comments")) is not None]
            shares_list = [_safe_int(p.get("shares")) for p in posts if _safe_int(p.get("shares")) is not None]

            total_views = sum(views_list) if views_list else None
            total_likes = sum(likes_list) if likes_list else None
            total_comments = sum(comments_list) if comments_list else None
            total_shares = sum(shares_list) if shares_list else None

            eng_rate: float | None = None
            if total_views and total_views > 0 and (likes_list or comments_list or shares_list):
                eng_total = (total_likes or 0) + (total_comments or 0) + (total_shares or 0)
                eng_rate = round(eng_total / total_views * 100.0, 2)

            total_posts = len(posts)
            partial_flags = {
                "total_posts": total_posts,
                "views_count": len(views_list),
                "likes_count": len(likes_list),
                "comments_count": len(comments_list),
                "shares_count": len(shares_list),
                "partial": bool(total_posts > 0 and any(
                    c < total_posts for c in (len(views_list), len(likes_list), len(comments_list), len(shares_list))
                )),
                "source": "stats_py_jsonl",
            }

            # 1) Recent-posts window metric row (M2: NEVER fall back to lifetime profile total_likes!)
            self.store.record_platform_metric(
                profile=profile,
                platform=plat,
                account_id=account_id,
                account_name=account_name,
                metric_window="recent_posts",
                collected_at=collected_at,
                collection_status="ok",
                followers=_safe_int(pl.get("followers")),
                total_views=total_views,
                likes=total_likes,
                comments=total_comments,
                shares=total_shares,
                engagement_rate=eng_rate,
                posts_count=total_posts,
                raw_meta=partial_flags,
            )
            metrics_saved += 1

            # 1b) Separate lifetime row when TikTok exposes lifetime profile total_likes (M2)
            if pl.get("total_likes") is not None:
                self.store.record_platform_metric(
                    profile=profile,
                    platform=plat,
                    account_id=account_id,
                    account_name=account_name,
                    metric_window="lifetime",
                    collected_at=collected_at,
                    collection_status="ok",
                    followers=_safe_int(pl.get("followers")),
                    likes=_safe_int(pl.get("total_likes")),
                    source="tiktok_profile_lifetime",
                )
                metrics_saved += 1

            # 2) Separate 28d metric row when YouTube exposes views_28d / watch_hours_28d
            if pl.get("views_28d") is not None or pl.get("watch_hours_28d") is not None:
                self.store.record_platform_metric(
                    profile=profile,
                    platform=plat,
                    account_id=account_id,
                    account_name=account_name,
                    metric_window="28d",
                    collected_at=collected_at,
                    collection_status="ok",
                    followers=_safe_int(pl.get("followers")),
                    total_views=_safe_int(pl.get("views_28d")),
                    watch_hours=_safe_float(pl.get("watch_hours_28d")),
                    source="youtube_studio_28d",
                )
                metrics_saved += 1

            # 3) Per-video performance records
            for p in posts:
                pvid = str(p.get("id") or "")
                if not pvid:
                    continue
                internal_id = str(p.get("file") or pvid)
                cat = cats.get(internal_id) or cats.get(pvid) or str(p.get("category") or "unknown")
                self.store.upsert_video_performance(
                    internal_video_id=internal_id,
                    platform=plat,
                    platform_video_id=pvid,
                    title=str(p.get("title") or ""),
                    category=cat,
                    published_at=str(p.get("at") or ""),
                    video_url=str(p.get("url") or ""),
                    views=_safe_int(p.get("views")),
                    likes=_safe_int(p.get("likes")),
                    comments=_safe_int(p.get("comments")),
                    shares=_safe_int(p.get("shares")),
                    watch_hours=_safe_float(p.get("watch_hours")),
                    retention_pct=_safe_float(p.get("retention_pct")),
                    last_collected_at=collected_at,
                )
                videos_saved += 1

        return {"metrics_saved": metrics_saved, "videos_saved": videos_saved, "errors": errors}

    def ingest_stats_dir(self, video_categories: dict[str, str] | None = None) -> dict[str, int]:
        stats_dir = self.social_data_dir / "stats"
        totals = {"files": 0, "metrics_saved": 0, "videos_saved": 0, "errors": 0}
        if not stats_dir.is_dir():
            return totals
        for jf in sorted(stats_dir.glob("*.jsonl")):
            try:
                lines = jf.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            totals["files"] += 1
            for line in lines:
                try:
                    snap = json.loads(line)
                except ValueError:
                    continue
                if isinstance(snap, dict):
                    res = self.ingest_snapshot(snap, video_categories=video_categories)
                    totals["metrics_saved"] += res["metrics_saved"]
                    totals["videos_saved"] += res["videos_saved"]
                    totals["errors"] += len(res["errors"])
        return totals

    # ---------- Period-over-period comparisons ----------

    def compare_period(
        self,
        platform: str,
        period: str = "7d",
        metric_window: str = "recent_posts",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """
        Compares equivalent consecutive time windows (`24h`, `7d`, `28d`, `30d`) for a platform.
        Returns explicit `insufficient_data` if either period lacks valid samples.
        """
        if period not in WINDOW_HOURS:
            raise ValueError(f"Unsupported period '{period}'. Use one of {tuple(WINDOW_HOURS)}")
        cur_dt = now_in_tz(self.config["timezone"], now)
        hours = WINDOW_HOURS[period]
        cur_start = cur_dt - timedelta(hours=hours)
        prev_start = cur_start - timedelta(hours=hours)

        rows = self.store.list_platform_metrics(platform=platform, metric_window=metric_window, limit=500)
        cur_rows, prev_rows = [], []
        for r in rows:
            if r["collection_status"] != "ok":
                continue
            try:
                ts = datetime.fromisoformat(r["collected_at"])
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=cur_dt.tzinfo)
                else:
                    ts = ts.astimezone(cur_dt.tzinfo)
            except ValueError:
                continue
            if cur_start <= ts <= cur_dt:
                cur_rows.append(r)
            elif prev_start <= ts < cur_start:
                prev_rows.append(r)

        def _latest_non_null(items: list[dict[str, Any]], key: str) -> float | None:
            for it in items:
                if it.get(key) is not None:
                    return float(it[key])
            return None

        cur_views = _latest_non_null(cur_rows, "total_views")
        prev_views = _latest_non_null(prev_rows, "total_views")
        cur_foll = _latest_non_null(cur_rows, "followers")
        prev_foll = _latest_non_null(prev_rows, "followers")
        cur_eng = _latest_non_null(cur_rows, "engagement_rate")
        prev_eng = _latest_non_null(prev_rows, "engagement_rate")

        def _delta(a: float | None, b: float | None) -> float | None:
            return round(a - b, 2) if (a is not None and b is not None) else None

        return {
            "platform": _normalize_platform(platform),
            "period": period,
            "metric_window": metric_window,
            "current_samples": len(cur_rows),
            "previous_samples": len(prev_rows),
            "status": "ok" if (cur_rows and prev_rows) else "insufficient_data",
            "followers": {"current": cur_foll, "previous": prev_foll, "delta": _delta(cur_foll, prev_foll)},
            "total_views": {"current": cur_views, "previous": prev_views, "delta": _delta(cur_views, prev_views)},
            "engagement_rate": {"current": cur_eng, "previous": prev_eng, "delta": _delta(cur_eng, prev_eng)},
        }

    def category_performance(self) -> dict[str, dict[str, Any]]:
        videos = self.store.list_videos(limit=500)
        groups: dict[str, list[dict[str, Any]]] = {}
        for v in videos:
            groups.setdefault(v["category"] or "unknown", []).append(v)
        out: dict[str, dict[str, Any]] = {}
        for cat, items in groups.items():
            views = [v["views"] for v in items if v["views"] is not None]
            engs = [
                (v["likes"] or 0) + (v["comments"] or 0) + (v["shares"] or 0)
                for v in items if v["views"] is not None and (v["likes"] is not None or v["comments"] is not None or v["shares"] is not None)
            ]
            out[cat] = {
                "videos": len(items),
                "total_views": sum(views) if views else None,
                "avg_views": round(sum(views) / len(views), 1) if views else None,
                "avg_interactions": round(sum(engs) / len(engs), 1) if engs else None,
                "sufficient_sample": len(views) >= self.config["min_sample_size"],
            }
        return out

    # ---------- AI Insights (Facts vs Hypotheses) ----------

    def generate_insights(self, report_date: str) -> list[dict[str, Any]]:
        created: list[dict[str, Any]] = []
        min_n = self.config["min_sample_size"]
        cat_perf = self.category_performance()

        # 1) Category comparison (fact only when both categories meet min_sample_size)
        lp = cat_perf.get("life_philosophy")
        fit = cat_perf.get("fitness")
        if lp and fit and lp["avg_views"] is not None and fit["avg_views"] is not None:
            both_ok = lp["sufficient_sample"] and fit["sufficient_sample"]
            leader = "life_philosophy" if lp["avg_views"] >= fit["avg_views"] else "fitness"
            insight_data = {
                "insight_key": f"cat_compare:{report_date}",
                "insight_type": "category_performance",
                "observation": (
                    f"{leader} averages more views ({cat_perf[leader]['avg_views']} vs "
                    f"{fit['avg_views'] if leader == 'life_philosophy' else lp['avg_views']})."
                ),
                "supporting_data": {"life_philosophy": lp, "fitness": fit},
                "confidence": "medium" if both_ok else "low",
                "is_hypothesis": not both_ok,
                "recommendation": (
                    f"Keep the 1/day alternating rotation; test stronger 0-3s opening hooks on the trailing category."
                ),
                "expected_outcome": "Narrow the avg-views gap while preserving balanced brand coverage.",
                "measurement_method": "Compare 7d avg_views per category across >=5 videos each.",
            }
            iid, _ = self.store.record_insight(**insight_data)
            created.append({**insight_data, "id": iid})

        # 2) Platform-level engagement observation
        for plat in ("tiktok", "youtube", "fanpage"):
            rows = self.store.list_platform_metrics(platform=plat, metric_window="recent_posts", limit=1)
            if not rows:
                continue
            r = rows[0]
            if r["collection_status"] != "ok":
                insight_data = {
                    "insight_key": f"plat_issue:{plat}:{report_date}",
                    "insight_type": "operational_alert",
                    "observation": f"{plat} analytics unavailable ({r['collection_status']}).",
                    "supporting_data": {"error": r["error_message"], "collected_at": r["collected_at"]},
                    "confidence": "high",
                    "is_hypothesis": False,
                    "recommendation": (
                        "Re-authenticate Facebook / Business Suite manually or configure FB_PAGE_ACCESS_TOKEN."
                        if plat == "fanpage"
                        else f"Inspect {plat} collection logs and verify session health."
                    ),
                    "expected_outcome": "Restore complete multi-platform visibility.",
                    "measurement_method": "Next scheduled analytics collection returns status='ok'.",
                }
                iid, _ = self.store.record_insight(**insight_data)
                created.append({**insight_data, "id": iid})
            elif r["engagement_rate"] is not None and r["engagement_rate"] < self.config["low_engagement_threshold_pct"]:
                enough = (r["posts_count"] or 0) >= min_n
                insight_data = {
                    "insight_key": f"low_eng:{plat}:{report_date}",
                    "insight_type": "engagement_gap",
                    "observation": f"{plat} engagement rate is {r['engagement_rate']}% across {r['posts_count']} recent posts.",
                    "supporting_data": {"engagement_rate": r["engagement_rate"], "posts_count": r["posts_count"]},
                    "confidence": "medium" if enough else "low",
                    "is_hypothesis": not enough,
                    "recommendation": "Test a reflective closing question / clear CTA in captions without altering brand identity.",
                    "expected_outcome": "Increase comment/like ratio over the next 7 days.",
                    "measurement_method": "Compare 7d engagement_rate vs baseline.",
                }
                iid, _ = self.store.record_insight(**insight_data)
                created.append({**insight_data, "id": iid})

        return created

    # ---------- Read-only Publication Metrics (Phase 1B-1) ----------

    @staticmethod
    def _parse_iso_to_tz_date(raw_ts: Any, tz_name: str = DEFAULT_TZ) -> str | None:
        """
        Parses an ISO-8601 timestamp into YYYY-MM-DD in `tz_name` (Asia/Ho_Chi_Minh).
        - Naive legacy timestamps are interpreted as `tz_name`.
        - Explicit timezone offsets (including 'Z') are converted to `tz_name`.
        - Empty or unparseable timestamps return None.
        """
        text = str(raw_ts or "").strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        tz = ZoneInfo(tz_name)
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tz)
        else:
            dt = dt.astimezone(tz)
        return dt.strftime("%Y-%m-%d")

    @staticmethod
    def _is_valid_sha256(val: Any) -> bool:
        return bool(re.fullmatch(r"[0-9a-fA-F]{64}", str(val or "").strip()))

    def compute_publication_metrics(
        self,
        report_date: str,
        *,
        db_path: Path | str | None = None,
        tz_name: str = "",
    ) -> dict[str, Any]:
        """
        Read-only publication metric calculator querying `publishing_jobs` only.
        Never modifies any database table or counts approval records (`post_reviews`).
        Does NOT deduplicate repeated uploads out of `platform_posts_published`.
        Returns None metric values ONLY when the source database cannot be reliably read.
        """
        tz = tz_name or self.config.get("timezone") or DEFAULT_TZ
        target_db = Path(db_path) if db_path is not None else Path(self.store.db_path)
        base_unavailable = {
            "status": "unavailable",
            "report_date": report_date,
            "timezone": tz,
            "source": "publishing_jobs",
            "source_coverage": "publishing_jobs_only",
            "covers_legacy_or_external_paths": False,
            "platform_posts_published": None,
            "unique_profile_platform_media": None,
            "unique_videos_published": None,
            "confirmed_unique_videos": None,
            "inferred_video_groups": None,
            "duplicate_publication_records": None,
            "published_url_recorded_count": None,
            "publisher_reported_count": None,
            "multiple_published_urls_per_media": [],
            "partial_data": True,
            "unparseable_timestamp_rows": 0,
            "invalid_or_missing_sha_rows": 0,
            "error": "",
        }
        if not target_db.is_file():
            return {**base_unavailable, "error": f"db_not_found:{target_db.name}"}

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{target_db}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='publishing_jobs'"
            ).fetchone()
            if not has_tbl:
                return {**base_unavailable, "error": "missing_table:publishing_jobs"}
            rows = conn.execute(
                """
                SELECT publishing_job_id, content_id, platform, profile,
                       video_path, media_sha256, status, published_url, published_at
                FROM publishing_jobs
                WHERE status = 'published'
                """
            ).fetchall()
        except Exception as exc:
            return {**base_unavailable, "error": f"query_error:{type(exc).__name__}:{exc}"}
        finally:
            if conn is not None:
                conn.close()

        platform_posts = 0
        unique_combo: set[tuple[str, str, str]] = set()
        confirmed_media: set[str] = set()
        inferred_media: set[str] = set()
        url_recorded_count = 0
        publisher_reported = 0
        unparseable_ts = 0
        invalid_sha = 0
        urls_by_combo: dict[tuple[str, str, str], list[str]] = {}

        for r in rows:
            day = self._parse_iso_to_tz_date(r["published_at"], tz)
            if day is None:
                unparseable_ts += 1
                continue
            if day != report_date:
                continue

            platform_posts += 1
            raw_sha = str(r["media_sha256"] or "").strip().lower()
            if self._is_valid_sha256(raw_sha):
                media_key = raw_sha
                confirmed_media.add(media_key)
            else:
                invalid_sha += 1
                fname = Path(str(r["video_path"] or "")).name.lower()
                media_key = f"unverified:{r['content_id']}:{fname}"
                inferred_media.add(media_key)

            profile = str(r["profile"] or "").strip()
            platform = str(r["platform"] or "").strip().lower()
            combo = (profile, platform, media_key)
            unique_combo.add(combo)

            pub_url = str(r["published_url"] or "").strip()
            if pub_url:
                url_recorded_count += 1
                urls_by_combo.setdefault(combo, [])
                if pub_url not in urls_by_combo[combo]:
                    urls_by_combo[combo].append(pub_url)
            else:
                publisher_reported += 1

        multiple_urls = [
            {
                "profile": k[0],
                "platform": k[1],
                "media_key": k[2],
                "urls": v,
            }
            for k, v in urls_by_combo.items()
            if len(v) > 1
        ]
        unique_combo_n = len(unique_combo)
        dup_records = max(0, platform_posts - unique_combo_n)
        partial = (unparseable_ts > 0) or (invalid_sha > 0)

        return {
            "status": "ok",
            "report_date": report_date,
            "timezone": tz,
            "source": "publishing_jobs",
            "source_coverage": "publishing_jobs_only",
            "covers_legacy_or_external_paths": False,
            "platform_posts_published": platform_posts,
            "unique_profile_platform_media": unique_combo_n,
            "unique_videos_published": len(confirmed_media),
            "confirmed_unique_videos": len(confirmed_media),
            "inferred_video_groups": len(inferred_media),
            "duplicate_publication_records": dup_records,
            "published_url_recorded_count": url_recorded_count,
            "publisher_reported_count": publisher_reported,
            "multiple_published_urls_per_media": multiple_urls,
            "partial_data": partial,
            "unparseable_timestamp_rows": unparseable_ts,
            "invalid_or_missing_sha_rows": invalid_sha,
            "error": "",
        }

    # ---------- Daily Management Report (8 sections) ----------

    def build_daily_report(
        self,
        *,
        report_date: str = "",
        now: datetime | None = None,
        allow_new_version: bool = False,
        community_stats: dict[str, Any] | None = None,
        operational_issues: list[dict[str, Any]] | None = None,
        videos_published_today: int | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """
        Builds and persists the 8-section Daily Channel Management Report.
        Never overwrites an existing report for the same date unless `allow_new_version=True`.
        """
        tz_name = self.config["timezone"]
        cur_dt = now_in_tz(tz_name, now)
        rdate = report_date or cur_dt.strftime("%Y-%m-%d")
        pub_metrics = self.compute_publication_metrics(rdate, tz_name=tz_name)
        if videos_published_today is None:
            videos_published_today = pub_metrics["unique_videos_published"]

        # Gather latest metric per platform (recent_posts window)
        platform_status: dict[str, Any] = {}
        issues: list[dict[str, Any]] = list(operational_issues or [])
        owner_attention: list[str] = []
        ok_count = 0
        total_views = 0
        has_any_views = False
        total_interactions = 0
        has_any_inter = False
        follower_growth = 0
        has_foll_delta = False

        for plat in ("tiktok", "youtube", "fanpage"):
            latest_rows = self.store.list_platform_metrics(platform=plat, metric_window="recent_posts", limit=1)
            latest = latest_rows[0] if latest_rows else None
            comp_7d = self.compare_period(plat, period="7d", metric_window="recent_posts", now=cur_dt)
            if not latest:
                platform_status[plat] = {"status": "unavailable", "metric": None, "compare_7d": comp_7d}
                continue
            platform_status[plat] = {"status": latest["collection_status"], "metric": latest, "compare_7d": comp_7d}
            if latest["collection_status"] == "ok":
                ok_count += 1
                if latest["total_views"] is not None:
                    total_views += int(latest["total_views"])
                    has_any_views = True
                if any(latest[k] is not None for k in ("likes", "comments", "shares")):
                    total_interactions += (latest["likes"] or 0) + (latest["comments"] or 0) + (latest["shares"] or 0)
                    has_any_inter = True
                fd = comp_7d["followers"]["delta"]
                if fd is not None:
                    follower_growth += int(fd)
                    has_foll_delta = True
            else:
                st = latest["collection_status"]
                if st == "checkpoint_required":
                    sev = "Critical"
                    recovery = "owner_manual_verification_required_no_retry"
                    owner_attention.append(
                        "Facebook / Business Suite (checkpoint_required — CRITICAL): manual verification required in FoxProfile. Do NOT retry automatically."
                    )
                elif st == "session_expired":
                    sev = "High"
                    recovery = "needs_manual_action"
                    owner_attention.append(
                        "Facebook / Business Suite (session_expired): re-authenticate manually in FoxProfile or configure FB_PAGE_ACCESS_TOKEN."
                    )
                else:
                    sev = "Medium"
                    recovery = "retry_next_run"
                issues.append({
                    "component": plat,
                    "severity": sev,
                    "error": latest["error_message"] or st,
                    "recovery_status": recovery,
                })

        overall_status = "Healthy"
        if any(i.get("severity") == "Critical" for i in issues):
            overall_status = "Critical"
        elif issues or ok_count == 0:
            overall_status = "Warning"

        insights = self.generate_insights(rdate)
        recommendations = [i["recommendation"] for i in insights if i.get("recommendation")]
        if not recommendations:
            recommendations = ["Maintain the approved Life Philosophy / Fitness rotation and collect more baseline metrics."]

        # Top & bottom videos
        all_videos = self.store.list_videos(limit=50)
        measured_videos = [v for v in all_videos if v["views"] is not None]
        best_videos = sorted(measured_videos, key=lambda v: v["views"], reverse=True)[:3]
        low_videos = sorted(measured_videos, key=lambda v: v["views"])[:2] if len(measured_videos) >= 4 else []
        cat_perf = self.category_performance()

        summary = {
            "videos_published_today": videos_published_today,
            "platform_posts_published": pub_metrics["platform_posts_published"],
            "unique_profile_platform_media": pub_metrics["unique_profile_platform_media"],
            "unique_videos_published": pub_metrics["unique_videos_published"],
            "confirmed_unique_videos": pub_metrics["confirmed_unique_videos"],
            "inferred_video_groups": pub_metrics["inferred_video_groups"],
            "duplicate_publication_records": pub_metrics["duplicate_publication_records"],
            "published_url_recorded_count": pub_metrics["published_url_recorded_count"],
            "publisher_reported_count": pub_metrics["publisher_reported_count"],
            "multiple_published_urls_per_media": pub_metrics["multiple_published_urls_per_media"],
            "publication_source": pub_metrics["source"],
            "publication_source_coverage": pub_metrics["source_coverage"],
            "covers_legacy_or_external_paths": pub_metrics["covers_legacy_or_external_paths"],
            "publication_metrics_status": pub_metrics["status"],
            "publication_metrics_partial": pub_metrics["partial_data"],
            "total_views": total_views if has_any_views else None,
            "total_interactions": total_interactions if has_any_inter else None,
            "follower_growth_7d": follower_growth if has_foll_delta else None,
            "platforms_operational": f"{ok_count}/3",
            "incidents_count": len(issues),
        }

        pub_detail_line = ""
        if pub_metrics["status"] == "ok":
            pub_detail_line = (
                f"scope={pub_metrics['source_coverage']}, "
                f"posts={pub_metrics['platform_posts_published']}, "
                f"unique_combo={pub_metrics['unique_profile_platform_media']}, "
                f"confirmed_videos={pub_metrics['confirmed_unique_videos']}, "
                f"inferred_groups={pub_metrics['inferred_video_groups']}, "
                f"duplicates={pub_metrics['duplicate_publication_records']}, "
                f"url_recorded={pub_metrics['published_url_recorded_count']}, "
                f"publisher_reported={pub_metrics['publisher_reported_count']}"
                + (", partial=true" if pub_metrics["partial_data"] else "")
            )

        # Render 8-section HTML report
        lines: list[str] = [
            f"📊 <b>DAILY CHANNEL MANAGEMENT REPORT</b>",
            f"Date: <b>{_esc(rdate)}</b> ({_esc(tz_name)})",
            f"Overall status: <b>{_esc(overall_status)}</b>",
            "",
            "<b>1. Executive Summary</b>",
            f"• Videos published today: {_fmt(videos_published_today)}",
        ]
        if pub_detail_line:
            lines.append(f"• Publication details: {_esc(pub_detail_line)}")
        lines.extend([
            f"• Total views (recent posts): {_fmt(summary['total_views'])}",
            f"• Total interactions: {_fmt(summary['total_interactions'])}",
            f"• Follower growth (7d): {_fmt(summary['follower_growth_7d'])}",
            f"• Platforms operational: {ok_count}/3",
            f"• Incidents: {len(issues)}",
            "",
            "<b>2. Platform Performance</b>",
        ])
        for plat, label in (("tiktok", "TikTok"), ("youtube", "YouTube"), ("fanpage", "Facebook")):
            info = platform_status[plat]
            m = info["metric"]
            if not m:
                lines.append(f"• <b>{label}</b>: status=unavailable (no snapshot yet)")
                continue
            if m["collection_status"] != "ok":
                lines.append(f"• <b>{label}</b>: status=<code>{_esc(m['collection_status'])}</code> — {_esc(m['error_message'][:140])}")
                continue
            w28_rows = self.store.list_platform_metrics(platform=plat, metric_window="28d", limit=1)
            w28_txt = ""
            if w28_rows:
                w = w28_rows[0]
                w28_txt = f" | 28d views={_fmt(w['total_views'])}, watch_h={_fmt(w['watch_hours'])}"
            d7 = info["compare_7d"]["total_views"]["delta"]
            d7_txt = f" ({'+' if d7 >= 0 else ''}{_fmt(d7)} vs prev 7d)" if d7 is not None else " (7d delta: insufficient data)"
            try:
                raw_meta = json.loads(m.get("raw_meta_json") or "{}")
            except (TypeError, ValueError):
                raw_meta = {}
            partial_note = ""
            if raw_meta.get("partial") and raw_meta.get("total_posts"):
                partial_note = f" [partial: {raw_meta.get('views_count', 0)}/{raw_meta['total_posts']} views, {raw_meta.get('likes_count', 0)}/{raw_meta['total_posts']} likes]"
            lines.append(
                f"• <b>{label}</b> ({_esc(m['account_name'] or m['account_id'])}): "
                f"followers={_fmt(m['followers'])}, views={_fmt(m['total_views'])}{d7_txt}, "
                f"likes={_fmt(m['likes'])}, comments={_fmt(m['comments'])}, shares={_fmt(m['shares'])}, "
                f"eng={_fmt(m['engagement_rate'])}%{w28_txt}{_esc(partial_note)}"
            )

        lines += ["", "<b>3. Video Performance</b>"]
        if best_videos:
            lines.append("Best-performing:")
            for v in best_videos:
                lines.append(f"• [{v['platform']}/{v['category']}] {_fmt(v['views'])} views — {_esc(v['title'][:60])}")
        if low_videos:
            lines.append("Lowest-performing:")
            for v in low_videos:
                lines.append(f"• [{v['platform']}/{v['category']}] {_fmt(v['views'])} views — {_esc(v['title'][:60])}")
        if cat_perf:
            for c, cp in cat_perf.items():
                suf = "" if cp["sufficient_sample"] else " (small sample)"
                lines.append(f"• Category {c}: {cp['videos']} videos, avg views={_fmt(cp['avg_views'])}{suf}")
        if not measured_videos:
            lines.append("• No measured video records yet.")

        lines += ["", "<b>4. Community Management</b>"]
        if community_stats:
            lines.append(
                f"• Received={_fmt(community_stats.get('received'))}, "
                f"answered={_fmt(community_stats.get('answered'))}, "
                f"pending={_fmt(community_stats.get('pending'))}, "
                f"failed={_fmt(community_stats.get('failed'))}"
            )
        else:
            lines.append("• API limitations apply: TikTok & Facebook Personal are manual_only; YouTube reply requires OAuth2.")

        lines += ["", "<b>5. AI Insights</b>"]
        if insights:
            for ins in insights:
                kind = "Hypothesis" if ins["is_hypothesis"] else "Fact"
                lines.append(f"• [{kind}/{ins['confidence']}] {_esc(ins['observation'])}")
        else:
            lines.append("• Insufficient historical data for new insights today.")

        lines += ["", "<b>6. AI Action Plan (Next 24h)</b>"]
        for rec in recommendations:
            lines.append(f"• {_esc(rec)}")

        lines += ["", "<b>7. Operational Issues</b>"]
        if issues:
            for iss in issues:
                lines.append(
                    f"• [{_esc(iss.get('severity', 'Medium'))}] {_esc(iss.get('component', 'system'))}: "
                    f"{_esc(iss.get('error', ''))[:140]} ({_esc(iss.get('recovery_status', 'open'))})"
                )
        else:
            lines.append("• None reported.")

        lines += ["", "<b>8. Owner Attention</b>"]
        if owner_attention:
            for oa in owner_attention:
                lines.append(f"• {_esc(oa)}")
        else:
            lines.append("• No urgent owner action required.")

        report_html = "\n".join(lines)
        return self.store.save_daily_report(
            report_date=rdate,
            timezone_name=tz_name,
            overall_status=overall_status,
            summary=summary,
            platform_status=platform_status,
            ai_analysis=insights,
            ai_recommendations=recommendations,
            unresolved_issues=issues,
            owner_attention=owner_attention,
            report_html=report_html,
            allow_new_version=allow_new_version,
            generated_at=cur_dt.isoformat(timespec="seconds"),
        )

    def platform_summary_text(self, platform: str) -> str:
        plat = _normalize_platform(platform)
        rows = self.store.list_platform_metrics(platform=plat, metric_window="recent_posts", limit=1)
        cap = PLATFORM_CAPABILITIES.get(plat, {})
        if not rows:
            return f"No analytics snapshots stored for {plat} yet. Capability: {cap.get('analytics', 'unknown')}"
        m = rows[0]
        if m["collection_status"] != "ok":
            return (
                f"{plat} analytics unavailable ({m['collection_status']}): {m['error_message'][:180]}\n"
                f"Collected at: {m['collected_at']}"
            )
        comp = self.compare_period(plat, period="7d")
        return (
            f"{plat.upper()} ({m['account_name'] or m['account_id']})\n"
            f"• Collected: {m['collected_at']} (window={m['metric_window']})\n"
            f"• Followers: {_fmt(m['followers'])} (7d delta: {_fmt(comp['followers']['delta'])})\n"
            f"• Views: {_fmt(m['total_views'])} (7d delta: {_fmt(comp['total_views']['delta'])})\n"
            f"• Likes: {_fmt(m['likes'])} | Comments: {_fmt(m['comments'])} | Shares: {_fmt(m['shares'])}\n"
            f"• Engagement: {_fmt(m['engagement_rate'])}% ({m['posts_count']} posts)"
        )
