# -*- coding: utf-8 -*-
"""Persistent SQLite storage (WAL mode) for social_manager."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def text_fingerprint(text: str) -> str:
    norm = " ".join((text or "").lower().strip().split())
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:16]


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS account_policies (
    account_id TEXT PRIMARY KEY,
    paused INTEGER NOT NULL DEFAULT 0,
    auto_reply_mode TEXT NOT NULL DEFAULT 'APPROVAL_REQUIRED',
    approved_categories TEXT NOT NULL DEFAULT '["positive_feedback"]',
    max_replies_per_hour INTEGER NOT NULL DEFAULT 10,
    max_engagements_per_day INTEGER NOT NULL DEFAULT 5,
    language TEXT NOT NULL DEFAULT 'auto',
    brand_tone TEXT NOT NULL DEFAULT 'friendly, supportive, evidence-based fitness coach',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    post_id TEXT NOT NULL DEFAULT '',
    post_context TEXT NOT NULL DEFAULT '',
    external_comment_id TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'en',
    category TEXT NOT NULL DEFAULT 'general_question',
    sentiment TEXT NOT NULL DEFAULT 'neutral',
    moderation_action TEXT NOT NULL DEFAULT 'none',
    status TEXT NOT NULL DEFAULT 'unanswered',
    created_at TEXT NOT NULL,
    UNIQUE(account_id, platform, external_comment_id)
);

CREATE TABLE IF NOT EXISTS reply_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    comment_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    draft_text TEXT NOT NULL,
    draft_hash TEXT NOT NULL,
    category TEXT NOT NULL,
    requires_approval INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',
    publish_method TEXT NOT NULL DEFAULT 'manual',
    publish_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(comment_id) REFERENCES comments(id)
);

CREATE TABLE IF NOT EXISTS discovery_posts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    external_url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '',
    relevance_score REAL NOT NULL DEFAULT 0.0,
    value_score REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'discovered',
    discovered_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS engagement_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    discovery_post_id INTEGER NOT NULL,
    account_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    target_url TEXT NOT NULL,
    comment_draft TEXT NOT NULL,
    draft_hash TEXT NOT NULL,
    quality_score REAL NOT NULL DEFAULT 0.0,
    status TEXT NOT NULL DEFAULT 'pending',
    publish_method TEXT NOT NULL DEFAULT 'manual',
    publish_note TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    decided_at TEXT NOT NULL DEFAULT '',
    published_at TEXT NOT NULL DEFAULT '',
    FOREIGN KEY(discovery_post_id) REFERENCES discovery_posts(id)
);

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_key TEXT NOT NULL UNIQUE,
    task_type TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    last_error TEXT NOT NULL DEFAULT '',
    scheduled_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    account_id TEXT NOT NULL DEFAULT '',
    action TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS audience_faq (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL,
    question_pattern TEXT NOT NULL UNIQUE,
    count INTEGER NOT NULL DEFAULT 1,
    sample_comment TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_report_deliveries (
    report_key TEXT PRIMARY KEY,
    status TEXT NOT NULL,
    chunks_sent INTEGER NOT NULL DEFAULT 0,
    total_chunks INTEGER NOT NULL DEFAULT 0,
    started_at TEXT NOT NULL DEFAULT '',
    completed_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    error TEXT NOT NULL DEFAULT ''
);
"""


class SocialStore:
    """Thread-safe persistent SQLite store for social_manager."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_db()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=15.0)
            conn.row_factory = sqlite3.Row
            # Configure busy_timeout BEFORE journal_mode=WAL to match content_strategy & analytics
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
        """Short RESERVED write transaction for multi-process-safe atomic claims."""
        with self._lock:
            conn = sqlite3.connect(str(self.db_path), timeout=20.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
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
        with self._conn() as conn:
            conn.executescript(SCHEMA_SQL)

    # ---------- global settings ----------

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self._conn() as conn:
            row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row["value"])
        except ValueError:
            return row["value"]

    def set_setting(self, key: str, value: Any) -> None:
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO settings(key, value, updated_at) VALUES(?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at""",
                (key, json.dumps(value, ensure_ascii=False), now_iso()),
            )

    # ---------- audit ----------

    def log_audit(self, actor: str, action: str, account_id: str = "", detail: dict[str, Any] | None = None) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO audit_log(at, actor, account_id, action, detail) VALUES(?, ?, ?, ?, ?)",
                (now_iso(), actor, account_id, action, json.dumps(detail or {}, ensure_ascii=False)[:2000]),
            )

    def recent_audit(self, limit: int = 30, account_id: str = "") -> list[dict[str, Any]]:
        with self._conn() as conn:
            if account_id:
                rows = conn.execute(
                    "SELECT * FROM audit_log WHERE account_id = ? ORDER BY id DESC LIMIT ?",
                    (account_id, limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---------- account policies ----------

    def get_policy(self, account_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM account_policies WHERE account_id = ?", (account_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["paused"] = bool(d["paused"])
        try:
            d["approved_categories"] = json.loads(d["approved_categories"])
        except ValueError:
            d["approved_categories"] = []
        return d

    def upsert_policy(self, account_id: str, **fields: Any) -> dict[str, Any]:
        cur = self.get_policy(account_id) or {
            "account_id": account_id,
            "paused": False,
            "auto_reply_mode": "APPROVAL_REQUIRED",
            "approved_categories": ["positive_feedback"],
            "max_replies_per_hour": 10,
            "max_engagements_per_day": 5,
            "language": "auto",
            "brand_tone": "friendly, supportive, evidence-based fitness coach",
        }
        cur.update(fields)
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO account_policies(
                       account_id, paused, auto_reply_mode, approved_categories,
                       max_replies_per_hour, max_engagements_per_day, language, brand_tone, updated_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(account_id) DO UPDATE SET
                       paused=excluded.paused,
                       auto_reply_mode=excluded.auto_reply_mode,
                       approved_categories=excluded.approved_categories,
                       max_replies_per_hour=excluded.max_replies_per_hour,
                       max_engagements_per_day=excluded.max_engagements_per_day,
                       language=excluded.language,
                       brand_tone=excluded.brand_tone,
                       updated_at=excluded.updated_at""",
                (
                    account_id,
                    1 if cur["paused"] else 0,
                    cur["auto_reply_mode"],
                    json.dumps(list(cur["approved_categories"]), ensure_ascii=False),
                    int(cur["max_replies_per_hour"]),
                    int(cur["max_engagements_per_day"]),
                    str(cur["language"]),
                    str(cur["brand_tone"]),
                    now_iso(),
                ),
            )
        return self.get_policy(account_id) or cur

    # ---------- comments & replies ----------

    def add_comment(
        self,
        account_id: str,
        platform: str,
        text: str,
        *,
        post_id: str = "",
        post_context: str = "",
        external_comment_id: str = "",
        author: str = "",
        language: str = "en",
        category: str = "general_question",
        sentiment: str = "neutral",
        moderation_action: str = "none",
    ) -> tuple[int, bool]:
        ext_id = external_comment_id.strip() or f"local:{text_fingerprint(f'{post_id}|{author}|{text}')}"
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO comments(
                       account_id, platform, post_id, post_context, external_comment_id,
                       author, text, language, category, sentiment, moderation_action, status, created_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'unanswered', ?)""",
                (
                    account_id, platform, post_id, post_context, ext_id,
                    author, text, language, category, sentiment, moderation_action, now_iso(),
                ),
            )
            if cur.rowcount == 1:
                return int(cur.lastrowid), True
            row = conn.execute(
                "SELECT id FROM comments WHERE account_id=? AND platform=? AND external_comment_id=?",
                (account_id, platform, ext_id),
            ).fetchone()
            return int(row["id"]), False

    def list_comments(self, status: str = "", account_id: str = "", limit: int = 20) -> list[dict[str, Any]]:
        clauses, params = [], []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if account_id:
            clauses.append("account_id = ?")
            params.append(account_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(f"SELECT * FROM comments {where} ORDER BY id DESC LIMIT ?", params).fetchall()
        return [dict(r) for r in rows]

    def get_comment(self, comment_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM comments WHERE id = ?", (comment_id,)).fetchone()
        return dict(row) if row else None

    def set_comment_status(self, comment_id: int, status: str) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE comments SET status = ? WHERE id = ?", (status, comment_id))

    def has_recent_reply_hash(self, account_id: str, draft_hash: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT 1 FROM reply_queue WHERE account_id=? AND draft_hash=? AND status IN ('pending','approved','published','manual_ready') LIMIT 1",
                (account_id, draft_hash),
            ).fetchone()
        return row is not None

    def count_recent_replies(self, account_id: str, window_seconds: int = 3600) -> int:
        cutoff = datetime.fromtimestamp(time.time() - window_seconds).isoformat(timespec="seconds")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM reply_queue WHERE account_id=? AND status='published' AND published_at >= ?",
                (account_id, cutoff),
            ).fetchone()
        return int(row["n"]) if row else 0

    def enqueue_reply(
        self,
        comment_id: int,
        account_id: str,
        platform: str,
        draft_text: str,
        category: str,
        requires_approval: bool,
        publish_method: str = "manual",
    ) -> int:
        dh = text_fingerprint(draft_text)
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT INTO reply_queue(
                       comment_id, account_id, platform, draft_text, draft_hash,
                       category, requires_approval, status, publish_method, created_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (comment_id, account_id, platform, draft_text, dh, category, 1 if requires_approval else 0, publish_method, now_iso()),
            )
            return int(cur.lastrowid)

    def get_reply(self, reply_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                """SELECT r.*, c.text AS comment_text, c.author AS comment_author, c.post_context
                   FROM reply_queue r JOIN comments c ON c.id = r.comment_id
                   WHERE r.id = ?""",
                (reply_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_reply_queue(self, status: str = "pending", account_id: str = "", limit: int = 20) -> list[dict[str, Any]]:
        clauses, params = [], []
        if status:
            clauses.append("r.status = ?")
            params.append(status)
        if account_id:
            clauses.append("r.account_id = ?")
            params.append(account_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(
                f"""SELECT r.*, c.text AS comment_text, c.author AS comment_author, c.post_context
                    FROM reply_queue r JOIN comments c ON c.id = r.comment_id
                    {where} ORDER BY r.id DESC LIMIT ?""",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def update_reply(self, reply_id: int, status: str, publish_note: str = "", published: bool = False) -> None:
        ts = now_iso()
        with self._conn() as conn:
            if published:
                conn.execute(
                    "UPDATE reply_queue SET status=?, publish_note=?, decided_at=COALESCE(NULLIF(decided_at,''),?), published_at=? WHERE id=?",
                    (status, publish_note, ts, ts, reply_id),
                )
            else:
                conn.execute(
                    "UPDATE reply_queue SET status=?, publish_note=?, decided_at=? WHERE id=?",
                    (status, publish_note, ts, reply_id),
                )

    # ---------- discovery & engagement ----------

    def add_discovery_post(
        self,
        platform: str,
        external_url: str,
        title: str,
        body: str,
        topic: str,
        relevance_score: float,
        value_score: float,
    ) -> tuple[int, bool]:
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO discovery_posts(
                       platform, external_url, title, body, topic,
                       relevance_score, value_score, status, discovered_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, 'discovered', ?)""",
                (platform, external_url.strip(), title[:300], body[:2000], topic, float(relevance_score), float(value_score), now_iso()),
            )
            if cur.rowcount == 1:
                return int(cur.lastrowid), True
            row = conn.execute("SELECT id FROM discovery_posts WHERE external_url = ?", (external_url.strip(),)).fetchone()
            return int(row["id"]), False

    def list_discovery_posts(self, limit: int = 20, status: str = "") -> list[dict[str, Any]]:
        with self._conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM discovery_posts WHERE status=? ORDER BY relevance_score DESC, id DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM discovery_posts ORDER BY relevance_score DESC, id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def has_engagement_duplicate(self, account_id: str, target_url: str, draft_hash: str) -> bool:
        with self._conn() as conn:
            row = conn.execute(
                """SELECT 1 FROM engagement_queue
                   WHERE account_id=? AND (target_url=? OR draft_hash=?)
                     AND status IN ('pending','approved','published','manual_ready')
                   LIMIT 1""",
                (account_id, target_url, draft_hash),
            ).fetchone()
        return row is not None

    def count_engagements_today(self, account_id: str) -> int:
        day = datetime.now().strftime("%Y-%m-%d")
        with self._conn() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM engagement_queue WHERE account_id=? AND status IN ('approved','published','manual_ready') AND created_at LIKE ?",
                (account_id, f"{day}%"),
            ).fetchone()
        return int(row["n"]) if row else 0

    def enqueue_engagement(
        self,
        discovery_post_id: int,
        account_id: str,
        platform: str,
        target_url: str,
        comment_draft: str,
        quality_score: float,
        publish_method: str = "manual",
    ) -> int:
        dh = text_fingerprint(comment_draft)
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT INTO engagement_queue(
                       discovery_post_id, account_id, platform, target_url, comment_draft,
                       draft_hash, quality_score, status, publish_method, created_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)""",
                (discovery_post_id, account_id, platform, target_url, comment_draft, dh, float(quality_score), publish_method, now_iso()),
            )
            return int(cur.lastrowid)

    def get_engagement(self, eng_id: int) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                """SELECT e.*, d.title AS post_title, d.topic AS post_topic
                   FROM engagement_queue e JOIN discovery_posts d ON d.id = e.discovery_post_id
                   WHERE e.id = ?""",
                (eng_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_engagement_queue(self, status: str = "", account_id: str = "", limit: int = 20) -> list[dict[str, Any]]:
        clauses, params = [], []
        if status:
            clauses.append("e.status = ?")
            params.append(status)
        if account_id:
            clauses.append("e.account_id = ?")
            params.append(account_id)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._conn() as conn:
            rows = conn.execute(
                f"""SELECT e.*, d.title AS post_title, d.topic AS post_topic
                    FROM engagement_queue e JOIN discovery_posts d ON d.id = e.discovery_post_id
                    {where} ORDER BY e.id DESC LIMIT ?""",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def update_engagement(self, eng_id: int, status: str, publish_note: str = "", published: bool = False) -> None:
        ts = now_iso()
        with self._conn() as conn:
            if published:
                conn.execute(
                    "UPDATE engagement_queue SET status=?, publish_note=?, decided_at=COALESCE(NULLIF(decided_at,''),?), published_at=? WHERE id=?",
                    (status, publish_note, ts, ts, eng_id),
                )
            else:
                conn.execute(
                    "UPDATE engagement_queue SET status=?, publish_note=?, decided_at=? WHERE id=?",
                    (status, publish_note, ts, eng_id),
                )

    # ---------- persistent tasks ----------

    def enqueue_task(self, task_key: str, task_type: str, account_id: str = "", payload: dict[str, Any] | None = None, scheduled_at: str = "") -> tuple[int, bool]:
        ts = now_iso()
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO tasks(task_key, task_type, account_id, payload, status, scheduled_at, created_at, updated_at)
                   VALUES(?, ?, ?, ?, 'pending', ?, ?, ?)""",
                (task_key, task_type, account_id, json.dumps(payload or {}, ensure_ascii=False), scheduled_at or ts, ts, ts),
            )
            if cur.rowcount == 1:
                return int(cur.lastrowid), True
            row = conn.execute("SELECT id FROM tasks WHERE task_key = ?", (task_key,)).fetchone()
            return int(row["id"]), False

    def due_tasks(self, limit: int = 10) -> list[dict[str, Any]]:
        ts = now_iso()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE status='pending' AND scheduled_at <= ? ORDER BY id ASC LIMIT ?",
                (ts, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    def update_task(self, task_id: int, status: str, last_error: str = "", inc_attempt: bool = False) -> None:
        with self._conn() as conn:
            if inc_attempt:
                conn.execute(
                    "UPDATE tasks SET status=?, last_error=?, attempts=attempts+1, updated_at=? WHERE id=?",
                    (status, last_error[:500], now_iso(), task_id),
                )
            else:
                conn.execute(
                    "UPDATE tasks SET status=?, last_error=?, updated_at=? WHERE id=?",
                    (status, last_error[:500], now_iso(), task_id),
                )

    def cancel_task(self, task_id: int) -> None:
        self.update_task(task_id, "cancelled")

    # ---------- audience FAQ ----------

    def record_faq(self, topic: str, question_pattern: str, sample_comment: str) -> None:
        pat = " ".join((question_pattern or "").lower().split())[:160]
        if not pat:
            return
        with self._conn() as conn:
            conn.execute(
                """INSERT INTO audience_faq(topic, question_pattern, count, sample_comment, updated_at)
                   VALUES(?, ?, 1, ?, ?)
                   ON CONFLICT(question_pattern) DO UPDATE SET
                       count = audience_faq.count + 1,
                       sample_comment = excluded.sample_comment,
                       updated_at = excluded.updated_at""",
                (topic, pat, sample_comment[:300], now_iso()),
            )

    def top_faqs(self, limit: int = 10) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM audience_faq ORDER BY count DESC, id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---------- daily report deliveries (PR5 atomic claim & chunk tracking) ----------

    def get_daily_report_delivery(self, report_key: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM daily_report_deliveries WHERE report_key = ?",
                (report_key,),
            ).fetchone()
        return dict(row) if row else None

    def get_latest_daily_report_delivery(self, status: str = "") -> dict[str, Any] | None:
        with self._conn() as conn:
            if status:
                row = conn.execute(
                    "SELECT * FROM daily_report_deliveries WHERE status = ? ORDER BY updated_at DESC LIMIT 1",
                    (status,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM daily_report_deliveries ORDER BY updated_at DESC LIMIT 1"
                ).fetchone()
        return dict(row) if row else None

    def db_integrity_ok(self) -> tuple[bool, str]:
        """Read-only SQLite integrity check for /health diagnostics."""
        try:
            with self._conn() as conn:
                res = str(conn.execute("PRAGMA integrity_check;").fetchone()[0])
            return res.lower() == "ok", res
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"[:160]

    def claim_daily_report_delivery(
        self,
        report_key: str,
        total_chunks: int,
        now_iso_str: str = "",
    ) -> tuple[bool, dict[str, Any]]:
        """
        Atomically claims `report_key` with `status='sending'` using `BEGIN IMMEDIATE`.
        Returns `(claimed, record)`. Never overwrites any existing delivery record.
        The transaction is committed immediately BEFORE any Telegram network call.
        """
        ts = now_iso_str or now_iso()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO daily_report_deliveries(
                       report_key, status, chunks_sent, total_chunks, started_at, completed_at, updated_at, error
                   ) VALUES(?, 'sending', 0, ?, ?, '', ?, '')""",
                (report_key, max(0, int(total_chunks)), ts, ts),
            )
            claimed = cur.rowcount == 1
            row = conn.execute(
                "SELECT * FROM daily_report_deliveries WHERE report_key = ?",
                (report_key,),
            ).fetchone()
        return claimed, dict(row)

    def update_daily_report_progress(
        self,
        report_key: str,
        *,
        chunks_sent: int,
        total_chunks: int,
        status: str,
        error: str = "",
        now_iso_str: str = "",
    ) -> dict[str, Any] | None:
        """
        Conditionally updates progress ONLY while `status = 'sending'` so a competing
        scheduler or unrelated transition can never overwrite completed/failed state.
        """
        ts = now_iso_str or now_iso()
        completed_at = ts if status == "sent" else ""
        with self._immediate_tx() as conn:
            conn.execute(
                """UPDATE daily_report_deliveries
                   SET chunks_sent = ?,
                       total_chunks = ?,
                       status = ?,
                       completed_at = CASE WHEN ? != '' THEN ? ELSE completed_at END,
                       updated_at = ?,
                       error = ?
                   WHERE report_key = ? AND status = 'sending'""",
                (
                    max(0, int(chunks_sent)),
                    max(0, int(total_chunks)),
                    status,
                    completed_at,
                    completed_at,
                    ts,
                    str(error or "")[:500],
                    report_key,
                ),
            )
            row = conn.execute(
                "SELECT * FROM daily_report_deliveries WHERE report_key = ?",
                (report_key,),
            ).fetchone()
        return dict(row) if row else None
