# -*- coding: utf-8 -*-
"""
Stage D.15 — Muse Quota Recovery Monitor & Safe Auto-Resume.

Safety guarantees:
- Read-only UI/DOM classification ONLY. Never sends a generation request during checks.
- Banner disappearance alone yields `AVAILABLE_UNVERIFIED`, NEVER `RECOVERY_CONFIRMED`.
- `RECOVERY_CONFIRMED` requires explicit positive evidence of available video quota.
- SQLite `BEGIN IMMEDIATE` transactions persist state transitions and deduplicate notifications.
- Automatic reactivation of `video_automation_enabled=true` is gated on ALL 7 safety checks
  and atomic temp-file + `os.replace` config update.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Iterator
from zoneinfo import ZoneInfo

from .canary_guard import CANARY_TERMINAL_STATES, CanaryGuard
from .muse_dispatch import build_continuation_prompt

logger = logging.getLogger(__name__)
VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"
DEFAULT_CHECK_INTERVAL_SECONDS = 1800.0  # 30 minutes conservative default
DEFAULT_REASSESS_INTERVAL_SECONDS = 86400.0  # 24 hours (Stage D.21)

_READONLY_QUOTA_DOM_JS = r"""() => {
  const txt = (document.body && document.body.innerText) ? document.body.innerText : '';
  const lines = txt.split(/\n+/).map(s => s.trim()).filter(Boolean);
  const exhausted = lines.find(l => /weekly video generation limit|upgrade now to create more videos/i.test(l)) || '';
  const positive = lines.find(l => /(\d+)\s*(videos?|generations?)\s*(remaining|left)|remaining\s*[:=]?\s*[1-9]\d*/i.test(l)) || '';
  const reset = lines.find(l => /(reset|resets|renew|renews)\b/i.test(l)) || '';
  const loginBtn = !!document.querySelector('a[href*="login"], a[href*="signin"], input[type="password"]');
  const loggedOutText = /log\s*in\s*to\s*continue|sign\s*in\s*to\s*continue|session\s*expired/i.test(txt);
  return {
    url: location.href,
    logged_in: !(loginBtn || loggedOutText),
    exhausted_banner: exhausted,
    positive_quota_evidence: positive,
    reset_text: reset,
    banner_checked: /muse/i.test(location.href),
  };
}"""


def inspect_running_profile_quota(
    profile: str,
    *,
    browser_factory: Callable[[str], Any] | None = None,
) -> dict[str, Any]:
    """
    Strictly read-only quota snapshot for an ALREADY-RUNNING FoxProfile browser.
    - NEVER launches a stopped browser (returns logged_in=False -> SESSION_ERROR).
    - NEVER clicks buttons, submits forms, navigates, or consumes Muse quota.
    """
    inspected_at = _now_iso()
    if browser_factory is None:
        from foxprofile.foxprofile_client import FoxProfileBrowser
        fb = FoxProfileBrowser(profile)
    else:
        fb = browser_factory(profile)

    try:
        if not fb.is_running():
            return {
                "profile": profile,
                "browser_running": False,
                "logged_in": False,
                "url": "",
                "exhausted_banner": "",
                "positive_quota_evidence": "",
                "reset_text": "",
                "banner_checked": False,
                "inspected_at": inspected_at,
            }
        tabs = fb.tabs()
        target_tab = None
        for idx, t in enumerate(tabs if isinstance(tabs, list) else []):
            u = str(t.get("url") if isinstance(t, dict) else t)
            if "muse" in u.lower():
                target_tab = idx
                break
        fb.tab = target_tab
        info = fb.evaluate(_READONLY_QUOTA_DOM_JS, timeout=20)
        if not isinstance(info, dict):
            return {"profile": profile, "browser_running": True, "error": "invalid_dom_response", "inspected_at": inspected_at}
        return {
            **info,
            "profile": profile,
            "browser_running": True,
            "inspected_at": inspected_at,
        }
    except BaseException as exc:
        return {
            "profile": profile,
            "browser_running": False,
            "error": f"{type(exc).__name__}: {exc}"[:300],
            "inspected_at": inspected_at,
        }

QUOTA_STATUSES = (
    "UNKNOWN",
    "EXHAUSTED",
    "AVAILABLE_UNVERIFIED",
    "RECOVERY_CONFIRMED",
    "SESSION_ERROR",
    "CHECK_ERROR",
)

_EXHAUSTED_RE = re.compile(
    r"(weekly video generation limit|upgrade now to create more videos)",
    re.IGNORECASE,
)
_LOGIN_RE = re.compile(r"(/login|/signin|log\s*in\s*to\s*continue|session\s*expired)", re.IGNORECASE)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS muse_quota_monitor_state (
    profile TEXT PRIMARY KEY,
    status TEXT NOT NULL DEFAULT 'UNKNOWN',
    evidence TEXT NOT NULL DEFAULT '',
    error_detail TEXT NOT NULL DEFAULT '',
    last_checked_at TEXT NOT NULL DEFAULT '',
    last_notified_status TEXT NOT NULL DEFAULT '',
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS muse_recovery_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL,
    old_status TEXT NOT NULL,
    new_status TEXT NOT NULL,
    evidence TEXT NOT NULL DEFAULT '',
    notified INTEGER NOT NULL DEFAULT 0,
    at TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


def classify_quota_ui(snapshot: dict[str, Any] | None) -> tuple[str, str, str]:
    """
    Pure, fail-closed classifier over a read-only Muse UI DOM snapshot.
    Returns `(status, evidence, error_detail)`.

    Expected snapshot keys (all optional, fail-closed when missing):
      - `url`: current page URL
      - `logged_in`: bool (False -> SESSION_ERROR)
      - `exhausted_banner`: matched quota banner text
      - `positive_quota_evidence`: explicit non-consuming UI indicator proving quota > 0
      - `error`: error string if inspection failed
    """
    if not isinstance(snapshot, dict):
        return "CHECK_ERROR", "", "invalid_snapshot_payload"
    err = str(snapshot.get("error") or "").strip()
    if err:
        return "CHECK_ERROR", "", err[:300]
    url = str(snapshot.get("url") or "")
    if snapshot.get("logged_in") is False or _LOGIN_RE.search(url):
        return "SESSION_ERROR", url[:200], "muse_session_requires_login"

    banner = str(snapshot.get("exhausted_banner") or "").strip()
    if banner and _EXHAUSTED_RE.search(banner):
        return "EXHAUSTED", banner[:300], ""

    positive = str(snapshot.get("positive_quota_evidence") or "").strip()
    if positive and snapshot.get("logged_in") is True and not re.search(r"remaining\s*[:=]?\s*0\b", positive, re.IGNORECASE):
        return "RECOVERY_CONFIRMED", positive[:300], ""

    if snapshot.get("banner_checked") is True and not banner:
        # Banner disappeared, but NO positive quota evidence -> DO NOT trigger generation!
        return "AVAILABLE_UNVERIFIED", "banner_absent_without_positive_evidence", ""

    return "UNKNOWN", "", ""


def compute_backoff_seconds(consecutive_errors: int, base_interval: float = DEFAULT_CHECK_INTERVAL_SECONDS) -> float:
    """Exponential backoff capped at 4 hours on repeated session/check errors."""
    n = max(0, int(consecutive_errors))
    if n <= 0:
        return float(base_interval)
    return min(4 * 3600.0, float(base_interval) * (2 ** min(n, 3)))


def evaluate_reactivation_gates(
    *,
    quota_status: str,
    continuation_canary_status: str,
    qa_passed: bool,
    all_required_platforms_published: bool,
    has_uncertain_ops: bool,
    owner: str,
    epoch: int,
    expected_epoch: int,
    safety_lock_active: bool,
) -> tuple[bool, list[str]]:
    """Checks ALL 7 mandatory gates before setting `video_automation_enabled=true`."""
    failures: list[str] = []
    if quota_status != "RECOVERY_CONFIRMED":
        failures.append(f"quota_not_confirmed:{quota_status}")
    if continuation_canary_status != "completed":
        failures.append(f"canary_not_completed:{continuation_canary_status}")
    if not qa_passed:
        failures.append("qa_not_passed")
    if not all_required_platforms_published:
        failures.append("publishing_incomplete")
    if has_uncertain_ops:
        failures.append("uncertain_ops_present")
    if owner != "channel_manager":
        failures.append(f"invalid_owner:{owner}")
    if int(epoch) != int(expected_epoch):
        failures.append(f"epoch_mismatch:{epoch}!={expected_epoch}")
    if safety_lock_active:
        failures.append("safety_lock_active")
    return len(failures) == 0, failures


def atomic_set_video_automation(config_path: Path | str, enabled: bool) -> dict[str, Any]:
    """Atomically updates `video_automation_enabled` via temp file + `os.replace`."""
    p = Path(config_path)
    raw = json.loads(p.read_text(encoding="utf-8"))
    raw["video_automation_enabled"] = bool(enabled)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    return raw


class MuseQuotaRecoveryMonitor:
    """Persistent, read-only Muse video quota monitor with deduplicated notifications."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        notify_fn: Callable[[str], bool] | None = None,
        base_interval_seconds: float = DEFAULT_CHECK_INTERVAL_SECONDS,
    ) -> None:
        self.db_path = Path(db_path) if db_path else DEFAULT_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.notify_fn = notify_fn
        self.base_interval_seconds = float(base_interval_seconds)
        self._lock = threading.Lock()
        self._init_db()

    @contextmanager
    def _immediate_tx(self) -> Iterator[sqlite3.Connection]:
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
            for stmt in [s.strip() for s in SCHEMA_SQL.split(";") if s.strip()]:
                conn.execute(stmt)

    def get_state(self, profile: str) -> dict[str, Any] | None:
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM muse_quota_monitor_state WHERE profile=?", (profile,)).fetchone()
        return dict(row) if row else None

    def list_log(self, profile: str = "", limit: int = 50) -> list[dict[str, Any]]:
        with self._immediate_tx() as conn:
            if profile:
                rows = conn.execute(
                    "SELECT * FROM muse_recovery_log WHERE profile=? ORDER BY id DESC LIMIT ?",
                    (profile, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM muse_recovery_log ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
        return [dict(r) for r in rows]

    def check_once(self, profile: str, snapshot_fn: Callable[[], dict[str, Any] | None]) -> dict[str, Any]:
        """Runs one non-concurrent, read-only quota check and persists transition + dedup notification."""
        if not self._lock.acquire(blocking=False):
            return {"status": "skipped_concurrent", "notified": False}
        try:
            try:
                snap = snapshot_fn()
            except Exception as exc:
                snap = {"error": f"{type(exc).__name__}: {exc}"}

            new_status, evidence, error_detail = classify_quota_ui(snap)
            ts = _now_iso()
            should_notify = False
            old_status = "UNKNOWN"
            consec_errors = 0

            with self._immediate_tx() as conn:
                row = conn.execute("SELECT * FROM muse_quota_monitor_state WHERE profile=?", (profile,)).fetchone()
                if row:
                    old_status = str(row["status"])
                    last_notified = str(row["last_notified_status"] or "")
                    prev_err = int(row["consecutive_errors"] or 0)
                else:
                    last_notified = ""
                    prev_err = 0

                consec_errors = (prev_err + 1) if new_status in ("SESSION_ERROR", "CHECK_ERROR") else 0
                should_notify = new_status != last_notified

                conn.execute(
                    """INSERT INTO muse_quota_monitor_state(
                           profile, status, evidence, error_detail, last_checked_at,
                           last_notified_status, consecutive_errors, updated_at
                       ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(profile) DO UPDATE SET
                           status=excluded.status,
                           evidence=excluded.evidence,
                           error_detail=excluded.error_detail,
                           last_checked_at=excluded.last_checked_at,
                           consecutive_errors=excluded.consecutive_errors,
                           updated_at=excluded.updated_at""",
                    (profile, new_status, evidence, error_detail, ts, last_notified, consec_errors, ts),
                )
                log_row_id = None
                if new_status != old_status or not row:
                    cur_log = conn.execute(
                        """INSERT INTO muse_recovery_log(profile, old_status, new_status, evidence, notified, at)
                           VALUES(?, ?, ?, ?, 0, ?)""",
                        (profile, old_status, new_status, evidence or error_detail, ts),
                    )
                    log_row_id = cur_log.lastrowid

            notified = False
            if should_notify and self.notify_fn is not None:
                msg = (
                    f"Muse Quota Monitor [{profile}]: {new_status}\n"
                    f"Evidence: {evidence or error_detail or 'none'}"
                )
                try:
                    notified = bool(self.notify_fn(msg))
                except Exception:
                    logger.exception("Quota monitor notification failed for profile=%s", profile)
                if notified:
                    with self._immediate_tx() as conn:
                        conn.execute(
                            "UPDATE muse_quota_monitor_state SET last_notified_status=?, updated_at=? WHERE profile=?",
                            (new_status, _now_iso(), profile),
                        )
                        if log_row_id is not None:
                            conn.execute("UPDATE muse_recovery_log SET notified=1 WHERE id=?", (log_row_id,))

            return {
                "profile": profile,
                "old_status": old_status,
                "status": new_status,
                "evidence": evidence,
                "error_detail": error_detail,
                "notified": notified,
                "consecutive_errors": consec_errors,
                "next_interval_seconds": compute_backoff_seconds(consec_errors, self.base_interval_seconds),
            }
        finally:
            self._lock.release()

    def prepare_continuation_canary(
        self,
        *,
        profile: str,
        new_canary_id: str,
        parent_canary_id: str,
        parent_job_key: str,
        parent_correlation_id: str,
        theme: str,
        missing_scenes: list[str],
        character_block: str = "",
        owner: str,
        epoch: int,
        expected_epoch: int,
        has_uncertain_dispatch: bool = False,
        target_duration_seconds: int = 30,
    ) -> dict[str, Any]:
        """
        Safely arms a NEW continuation canary (`max_jobs=1`) ONLY when:
        - quota status is `RECOVERY_CONFIRMED`
        - owner == `channel_manager` and epoch matches
        - no uncertain dispatch exists
        - old failed canary remains terminal and is NEVER reopened
        """
        new_cid = str(new_canary_id or "").strip()
        parent_cid = str(parent_canary_id or "").strip()
        if not self._lock.acquire(blocking=False):
            return {"allowed": False, "reason": "skipped_concurrent"}
        try:
            st = self.get_state(profile)
            if not st or st["status"] != "RECOVERY_CONFIRMED":
                return {"allowed": False, "reason": f"quota_not_confirmed:{st['status'] if st else 'missing'}"}
            if owner != "channel_manager":
                return {"allowed": False, "reason": f"invalid_owner:{owner}"}
            if int(epoch) != int(expected_epoch):
                return {"allowed": False, "reason": f"epoch_mismatch:{epoch}!={expected_epoch}"}
            # Cross-check muse_dispatch_log directly in SQLite (fail-closed)
            db_uncertain = False
            with self._immediate_tx() as conn:
                has_tbl = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='muse_dispatch_log'"
                ).fetchone()
                if has_tbl:
                    cnt = conn.execute(
                        "SELECT COUNT(*) FROM muse_dispatch_log WHERE profile=? AND status IN ('uncertain','dispatching')",
                        (profile,),
                    ).fetchone()[0]
                    db_uncertain = int(cnt or 0) > 0
            if has_uncertain_dispatch or db_uncertain:
                return {"allowed": False, "reason": "uncertain_dispatch_present"}
            if new_cid == parent_cid:
                return {"allowed": False, "reason": "cannot_reuse_parent_canary_id"}

            cg = CanaryGuard(self.db_path)
            parent = cg.get(parent_cid)
            if parent and parent["state"] not in CANARY_TERMINAL_STATES:
                return {"allowed": False, "reason": f"parent_canary_not_terminal:{parent['state']}"}

            guard = cg.arm(
                new_cid,
                profile,
                max_jobs=1,
                armed_by="quota_recovery_monitor",
                note=f"Continuation of {parent_job_key} ({parent_correlation_id})",
            )
            prompt = build_continuation_prompt(
                theme=theme,
                missing_scenes=missing_scenes,
                character_block=character_block,
                original_job_key=parent_job_key,
                original_correlation_id=parent_correlation_id,
                target_duration_seconds=target_duration_seconds,
            )
            return {"allowed": True, "canary": guard, "prompt": prompt, "parent_job_key": parent_job_key}
        finally:
            self._lock.release()

    def pick_rotating_available_profile(
        self,
        profiles: list[str],
        *,
        anchor_date: str = "2026-12-23",
        now: datetime | None = None,
        allow_unverified: bool = True,
    ) -> dict[str, Any]:
        """
        Deterministically rotates through `profiles` by calendar day (`Asia/Ho_Chi_Minh`)
        while automatically skipping profiles in `EXHAUSTED`, `SESSION_ERROR`, or `CHECK_ERROR`.
        """
        clean = [str(p).strip() for p in profiles if str(p).strip()]
        if not clean:
            return {"selected": None, "reason": "no_profiles_configured", "checked": []}
        cur = (now.astimezone(VN_TZ) if (now and now.tzinfo) else (now.replace(tzinfo=VN_TZ) if now else datetime.now(VN_TZ))).date()
        try:
            anchor = datetime.strptime(anchor_date, "%Y-%m-%d").date()
        except ValueError:
            anchor = cur
        start_idx = (cur - anchor).days % len(clean)
        ordered = [clean[(start_idx + i) % len(clean)] for i in range(len(clean))]
        checked: list[dict[str, str]] = []
        blocked_statuses = {"EXHAUSTED", "SESSION_ERROR", "CHECK_ERROR"}

        for prof in ordered:
            st = self.get_state(prof)
            status = str(st["status"]) if st else "UNKNOWN"
            checked.append({"profile": prof, "status": status})
            if status in blocked_statuses:
                continue
            if status in ("RECOVERY_CONFIRMED", "AVAILABLE"):
                return {"selected": prof, "reason": status, "checked": checked, "preferred": ordered[0]}
            if allow_unverified and status in ("AVAILABLE_UNVERIFIED", "UNKNOWN"):
                return {"selected": prof, "reason": status, "checked": checked, "preferred": ordered[0]}

        return {"selected": None, "reason": "all_profiles_unavailable", "checked": checked, "preferred": ordered[0]}

    def reassess_profiles(
        self,
        profiles: list[str],
        snapshot_for_profile: Callable[[str], dict[str, Any] | None],
        *,
        min_interval_seconds: float = DEFAULT_REASSESS_INTERVAL_SECONDS,
        now: datetime | None = None,
        force: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Scheduled, idempotent, read-only reassessment across independent accounts (Stage D.21).
        - Default interval: 24h (`Asia/Ho_Chi_Minh`).
        - Skips accounts checked more recently than `min_interval_seconds` unless `force=True`.
        - Reuses `check_once()` for concurrency protection, DB persistence, and dedup notifications.
        - Never launches browsers, generates videos, dispatches jobs, or publishes content.
        """
        cur = now.astimezone(VN_TZ) if (now and now.tzinfo) else (now.replace(tzinfo=VN_TZ) if now else datetime.now(VN_TZ))
        results: list[dict[str, Any]] = []
        for raw_prof in profiles:
            prof = str(raw_prof or "").strip()
            if not prof:
                continue
            prev = self.get_state(prof)
            if not force and prev and prev.get("last_checked_at"):
                try:
                    last_dt = datetime.fromisoformat(str(prev["last_checked_at"]))
                    if last_dt.tzinfo is None:
                        last_dt = last_dt.replace(tzinfo=VN_TZ)
                    elapsed = (cur - last_dt).total_seconds()
                    if elapsed < float(min_interval_seconds):
                        results.append(
                            {
                                "profile": prof,
                                "old_status": str(prev.get("status") or "UNKNOWN"),
                                "status": str(prev.get("status") or "UNKNOWN"),
                                "skipped": True,
                                "reason": "not_due",
                                "elapsed_seconds": round(elapsed, 1),
                                "last_checked_at": str(prev.get("last_checked_at")),
                                "notified": False,
                            }
                        )
                        continue
                except ValueError:
                    pass
            res = self.check_once(prof, lambda p=prof: snapshot_for_profile(p))
            res["skipped"] = res.get("status") == "skipped_concurrent"
            results.append(res)
        return results
