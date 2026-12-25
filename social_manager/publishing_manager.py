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

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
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

# Verified pre-submit failure exit codes from social_post/{fox_common,fb_safety,tiktok_post,youtube_post}.py:
#   2 = EXIT_NO_FILE, 3 = EXIT_NOT_LOGGED_IN, 4 = EXIT_WRONG_PAGE,
#   5 = EXIT_FOX_UNAVAILABLE, 6 = EXIT_WRONG_ACCOUNT / EXIT_COOLDOWN,
#   7 = EXIT_DAILY_LIMIT (YouTube), 10 = EXIT_DRYRUN_REQUIRED.
# Exit code 8 (EXIT_UNCERTAIN), 1 (EXIT_ERROR), and ANY unknown nonzero code are
# classified as `uncertain` so an ambiguous post-submit failure is never blindly retried (R2-M1).
PRE_SUBMIT_FAILURE_CODES = frozenset({2, 3, 4, 5, 6, 7, 10})
EXIT_UNCERTAIN_CODE = 8
EXIT_POLICY_BLOCKED_CODE = 12


def classify_exit_code(returncode: int, output_tail: str = "") -> dict[str, Any]:
    """Fail-closed subprocess exit code classifier (R2-M1 + Phase 2.2 preflight guard)."""
    tail = str(output_tail or "")[-300:]
    if returncode == 0:
        return {"ok": True, "status": "published", "error": ""}
    if returncode == EXIT_UNCERTAIN_CODE:
        return {"ok": False, "status": "uncertain", "error": f"exit_8_uncertain: {tail}"}
    if returncode == EXIT_POLICY_BLOCKED_CODE:
        # Only treat exit 12 as preflight-blocked when explicitly stamped POLICY_BLOCKED
        # (guaranteed before browser launch/navigation/upload/submit). Any other exit 12
        # remains `uncertain` so ambiguous failures are never blindly retried.
        if "POLICY_BLOCKED" in tail:
            return {
                "ok": False,
                "status": "failed",
                "reason_code": "policy_blocked_preflight",
                "error": f"policy_blocked_preflight_exit_12: {tail}",
            }
        return {"ok": False, "status": "uncertain", "error": f"ambiguous_exit_12: {tail}"}
    if returncode in PRE_SUBMIT_FAILURE_CODES:
        return {"ok": False, "status": "failed", "error": f"pre_submit_exit_{returncode}: {tail}"}
    return {"ok": False, "status": "uncertain", "error": f"ambiguous_exit_{returncode}: {tail}"}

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
    media_sha256 TEXT NOT NULL DEFAULT '',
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
CREATE INDEX IF NOT EXISTS idx_pub_jobs_media_scope ON publishing_jobs(profile, platform, media_sha256, status);

CREATE TABLE IF NOT EXISTS publishing_reconciliation_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    publishing_job_id TEXT NOT NULL,
    content_id TEXT NOT NULL,
    platform TEXT NOT NULL,
    old_status TEXT NOT NULL,
    new_status TEXT NOT NULL,
    published_url TEXT NOT NULL DEFAULT '',
    verification_source TEXT NOT NULL DEFAULT 'manual',
    resolved_by TEXT NOT NULL,
    notes TEXT NOT NULL,
    resolved_at TEXT NOT NULL
);
"""

RECONCILE_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "publishing": frozenset({"uncertain"}),
    "uncertain": frozenset({"published", "failed", "pending"}),
}


def compute_media_sha256(video_path: str | Path) -> str:
    """Returns lowercase hex SHA256 for an existing regular file, else '' (preserves fake paths in tests)."""
    raw = str(video_path or "").strip()
    if not raw:
        return ""
    p = Path(raw)
    try:
        if not p.is_file():
            return ""
        h = hashlib.sha256()
        with p.open("rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return ""


def _now_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


def _norm_platform(p: str) -> str:
    v = (p or "").strip().lower()
    if v in ("fb", "facebook", "fanpage"):
        return "fanpage"
    return v


def build_fanpage_plan(
    *,
    page: str,
    video_file: str,
    video_caption: str = "",
    photo_files: list[str] | None = None,
    photo_caption: str = "",
    video_cover: str = "",
    video_delay_hours: float = 0,
    video_at: str = "",
    asset_id: str = "",
) -> list[dict[str, Any]]:
    """Builds and validates a `fanpage_jobs`-compatible JSON plan for `fanpage_post.py --plan`."""
    if not str(page or "").strip():
        raise ValueError("fanpage plan requires non-empty 'page'")
    if not str(video_file or "").strip():
        raise ValueError("fanpage plan requires non-empty 'video_file'")
    job: dict[str, Any] = {
        "page": str(page).strip(),
        "photo_files": list(photo_files or []),
        "photo_caption": str(photo_caption or ""),
        "video_file": str(video_file).strip(),
        "video_caption": str(video_caption or ""),
        "video_cover": str(video_cover or ""),
        "video_delay_hours": video_delay_hours,
        "photo_status": "done" if not photo_files else "pending",
        "video_status": "pending",
    }
    if str(asset_id or "").strip():
        job["asset_id"] = str(asset_id).strip()
    if not photo_files:
        job["video_at"] = str(video_at or datetime.now().isoformat(timespec="minutes"))
    return [job]


def write_fanpage_plan(plan: list[dict[str, Any]], dest_path: Path | str) -> Path:
    """Atomically writes a validated `fanpage_jobs` JSON plan file."""
    dst = Path(dest_path)
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_suffix(".tmp")
    tmp.write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, dst)
    return dst


def build_legacy_command(
    platform: str,
    *,
    profile: str,
    video_path: str = "",
    plan_path: str = "",
    caption: str = "",
    caption_file: str = "",
    title: str = "",
    expect_account: str = "",
    expect_channel: str = "",
    thumbs: list[str] | None = None,
    only_pages: list[str] | None = None,
    no_post: bool = False,
) -> list[str]:
    """
    Builds argv matching the VERIFIED argparse parsers of `social_post/*_post.py` (H2).
    Never uses shell strings. Rejects passing a raw MP4 to `fanpage_post.py --plan`.
    """
    plat = _norm_platform(platform)
    if plat == "tiktok":
        vp = Path(video_path)
        cmd = ["tiktok_post.py", "--profile", profile, "--folder", str(vp.parent), "--file", vp.name]
        if expect_account:
            cmd += ["--expect-account", expect_account]
        if caption_file:
            cmd += ["--caption-file", caption_file]
        elif caption:
            cmd += ["--caption", caption]
        if no_post:
            cmd.append("--no-post")
        return cmd
    if plat == "youtube":
        vp = Path(video_path)
        cmd = ["youtube_post.py", "--profile", profile, "--folder", str(vp.parent), "--file", vp.name]
        if expect_channel:
            cmd += ["--expect-channel", expect_channel]
        if title:
            cmd += ["--title", title]
        if caption_file:
            cmd += ["--caption-file", caption_file]
        elif caption:
            cmd += ["--caption", caption]
        if thumbs:
            cmd += ["--thumbs", *thumbs]
        if no_post:
            cmd.append("--no-post")
        return cmd
    if plat == "fanpage":
        target = plan_path or video_path
        if not target or str(target).lower().endswith((".mp4", ".mov", ".mkv", ".webm")):
            raise ValueError("fanpage_post.py --plan requires a fanpage_jobs JSON file, not a raw video path")
        cmd = ["fanpage_post.py", "--profile", profile, "--plan", str(target)]
        if only_pages:
            cmd += ["--only", *only_pages]
        if no_post:
            cmd.append("--no-post")
        return cmd
    raise ValueError(f"Unsupported platform '{platform}'.")


class FoxProfileSubprocessExecutor:
    """
    Safe subprocess executor (shell=False) reusing existing `social_post/*_post.py` adapters
    and FoxProfile sessions, with injectable `run_fn` and `net_slot` hooks for offline testing.
    """

    def __init__(
        self,
        social_post_dir: Path | str | None = None,
        *,
        timeout: float = 1800.0,
        python_exe: str = "",
        run_fn: Callable[..., Any] | None = None,
        acquire_slot_fn: Callable[[str], Any] | None = None,
        release_slot_fn: Callable[[Any], None] | None = None,
    ) -> None:
        self.social_post_dir = Path(social_post_dir) if social_post_dir else (Path(__file__).resolve().parent.parent / "social_post")
        self.timeout = float(timeout)
        self.python_exe = python_exe or sys.executable
        self.run_fn = run_fn or subprocess.run
        self.acquire_slot_fn = acquire_slot_fn
        self.release_slot_fn = release_slot_fn

    def __call__(self, job: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        plat = _norm_platform(job["platform"])
        profile = str(job.get("profile") or "")
        video_path = str(job.get("video_path") or "")
        if plat in ("tiktok", "youtube") and not video_path:
            return {"ok": False, "status": "failed", "error": "missing_video_path"}
        try:
            script_argv = build_legacy_command(plat, profile=profile, video_path=video_path, **kwargs)
        except ValueError as exc:
            return {"ok": False, "status": "failed", "error": str(exc)}

        slot = None
        if self.acquire_slot_fn is not None:
            slot = self.acquire_slot_fn(f"publish {plat} {profile}")
            if not slot:
                return {"ok": False, "status": "failed", "error": "net_slot_unavailable"}
        try:
            proc = self.run_fn(
                [self.python_exe, *script_argv],
                cwd=str(self.social_post_dir),
                shell=False,
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            stdout_txt = str(getattr(proc, "stdout", "") or "")
            stderr_txt = str(getattr(proc, "stderr", "") or "")
            combined = (stdout_txt + ("\n" + stderr_txt if stderr_txt else "")).strip()
            tail = combined[-1000:] if combined else ""
            res = classify_exit_code(int(proc.returncode), tail)
            if combined:
                res["output"] = combined[-4000:]
            return res
        except subprocess.TimeoutExpired:
            return {"ok": False, "status": "uncertain", "error": f"subprocess_timeout_{self.timeout}s"}
        except Exception as exc:
            return {"ok": False, "status": "uncertain", "error": f"{type(exc).__name__}: {exc}"[:300]}
        finally:
            if slot is not None and self.release_slot_fn is not None:
                self.release_slot_fn(slot)


_PUBLISHED_URL_RE = re.compile(r"https?://(?:youtu\.be/|www\.youtube\.com/[^\s\"']+|youtube\.com/[^\s\"']+|www\.tiktok\.com/[^\s\"']+|www\.facebook\.com/[^\s\"']+|fb\.watch/[^\s\"']+)[^\s\"']*", re.IGNORECASE)


def extract_published_url(output_text: str) -> str:
    """Extracts the last verifiable published URL emitted by a platform executor, if any."""
    matches = _PUBLISHED_URL_RE.findall(str(output_text or ""))
    return matches[-1].rstrip(".,;)") if matches else ""


class FoxProfilePublishingCallback:
    """
    Production `publish_fn` adapter connecting `PublishingManager` to the existing
    `FoxProfileSubprocessExecutor` using `social_post/data/post_map.json` account mappings.

    Never modifies cookies, credentials, or browser profiles.
    """

    def __init__(
        self,
        *,
        executor: FoxProfileSubprocessExecutor | None = None,
        post_map_path: Path | str | None = None,
        plans_dir: Path | str | None = None,
    ) -> None:
        base = Path(__file__).resolve().parent.parent / "social_post" / "data"
        self.executor = executor or FoxProfileSubprocessExecutor()
        self.post_map_path = Path(post_map_path) if post_map_path else (base / "post_map.json")
        self.plans_dir = Path(plans_dir) if plans_dir else (base / "jobs")

    def _load_profile_map(self, profile: str) -> tuple[str, dict[str, Any]]:
        if not self.post_map_path.is_file():
            return profile, {}
        try:
            raw = json.loads(self.post_map_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return profile, {}
        if not isinstance(raw, dict):
            return profile, {}
        profiles = raw.get("profiles") if isinstance(raw.get("profiles"), dict) else {}
        entry = profiles.get(profile)
        if isinstance(entry, dict) and entry:
            return profile, dict(entry)
        # Fallback: resolve routed Muse profile (e.g. dacdong.na / dacdong.hcm) to owning authenticated profile
        routes = raw.get("routes") if isinstance(raw.get("routes"), dict) else {}
        route = routes.get(profile)
        if isinstance(route, dict):
            want_fp = set(str(x) for x in (route.get("fanpage") or []))
            want_tt = set(str(x) for x in (route.get("tiktok") or []))
            want_yt = set(str(x) for x in (route.get("youtube") or []))
            for owner_name, owner_cfg in profiles.items():
                if not isinstance(owner_cfg, dict):
                    continue
                fp_ids = {str(fp.get("id")) for fp in (owner_cfg.get("fanpages") or []) if isinstance(fp, dict) and fp.get("id")}
                tt_id = str(owner_cfg.get("tiktok") or "")
                yt_id = str(owner_cfg.get("youtube") or "")
                if (want_fp and want_fp & fp_ids) or (want_tt and tt_id in want_tt) or (want_yt and yt_id in want_yt):
                    return str(owner_name), dict(owner_cfg)
        return profile, {}

    @staticmethod
    def _load_post_json(video_path: str) -> dict[str, Any]:
        if not video_path:
            return {}
        vp = Path(video_path)
        meta_path = vp.with_suffix(".post.json")
        if not meta_path.is_file():
            return {}
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return meta if isinstance(meta, dict) else {}

    @staticmethod
    def _format_tags(meta: dict[str, Any]) -> str:
        tags = meta.get("hashtags") or []
        if isinstance(tags, str):
            tags = re.split(r"[\s,]+", tags)
        clean = []
        for t in tags:
            s = str(t).strip()
            if not s:
                continue
            s = "#" + s.lstrip("#").replace(" ", "")
            if len(s) > 1 and s not in clean:
                clean.append(s)
        return " ".join(clean)

    @classmethod
    def _load_post_json_title(cls, video_path: str) -> str:
        meta = cls._load_post_json(video_path)
        title = str(meta.get("title") or "").strip()
        if not title:
            titles = meta.get("titles") or []
            if isinstance(titles, list) and titles:
                title = str(titles[0] or "").strip()
        return title.replace("<", "").replace(">", "")[:100]

    @classmethod
    def _load_post_json_caption(cls, video_path: str, platform: str) -> str:
        meta = cls._load_post_json(video_path)
        if not meta:
            return ""
        tags = cls._format_tags(meta)
        title = cls._load_post_json_title(video_path)
        desc = str(meta.get("description") or "").strip()
        desc_with_tags = f"{desc}\n\n{tags}".strip() if desc and tags else (desc or tags)
        if platform == "fanpage":
            return str(meta.get("facebook") or desc_with_tags or title).strip()
        if platform == "tiktok":
            raw = str(meta.get("tiktok") or (f"{title} {tags}" if title else tags) or desc).strip()
            # Keep single-line so tiktok_post.py uses execCommand('insertText') instead of flaky Draft.js key typing.
            return re.sub(r"\s+", " ", raw).strip()[:2200]
        if platform == "youtube":
            return desc_with_tags[:5000]
        return ""

    @staticmethod
    def _find_cover_thumbs(video_path: str) -> list[str]:
        if not video_path:
            return []
        vp = Path(video_path)
        if not vp.parent.is_dir():
            return []
        image_ext = {".jpg", ".jpeg", ".png", ".webp"}
        cover_re = re.compile(r"\.cover(\d+)$", re.I)
        found: list[tuple[int, Path]] = []
        prefix = f"{vp.stem}.cover".lower()
        for f in vp.parent.iterdir():
            if not f.is_file() or f.suffix.lower() not in image_ext:
                continue
            if not f.name.lower().startswith(prefix):
                continue
            m = cover_re.search(f.stem)
            if m:
                found.append((int(m.group(1)), f))
        found.sort(key=lambda pair: pair[0])
        return [str(p) for _, p in found[:3]]

    def _write_caption_file(self, safe_cid: str, platform: str, text: str) -> str:
        self.plans_dir.mkdir(parents=True, exist_ok=True)
        dst = self.plans_dir / f"cm_{safe_cid}_{platform}.txt"
        tmp = dst.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, dst)
        return str(dst)

    def __call__(self, job: dict[str, Any]) -> dict[str, Any]:
        plat = _norm_platform(job.get("platform") or "")
        profile = str(job.get("profile") or "").strip()
        video_path = str(job.get("video_path") or "").strip()
        content_id = str(job.get("content_id") or "job").strip()
        safe_cid = re.sub(r"[^A-Za-z0-9_.-]+", "_", content_id).strip("_") or "job"
        auth_profile, pm = self._load_profile_map(profile)
        kwargs: dict[str, Any] = {}

        if plat == "fanpage":
            fanpages = pm.get("fanpages") or []
            if not fanpages or not isinstance(fanpages[0], dict) or not fanpages[0].get("name"):
                return {"ok": False, "status": "failed", "error": f"missing_fanpage_mapping_for_{profile}"}
            if not video_path:
                return {"ok": False, "status": "failed", "error": "missing_video_path"}
            page_name = str(fanpages[0]["name"])
            page_asset_id = str(fanpages[0].get("asset_id") or fanpages[0].get("id") or "").strip()
            caption = str(job.get("caption") or "").strip() or self._load_post_json_caption(video_path, "fanpage")
            plan = build_fanpage_plan(page=page_name, video_file=video_path, video_caption=caption, asset_id=page_asset_id)
            plan_path = write_fanpage_plan(plan, self.plans_dir / f"cm_{safe_cid}_fanpage.json")
            kwargs["plan_path"] = str(plan_path)
            kwargs["only_pages"] = [page_name]
        elif plat == "tiktok":
            acct = str(pm.get("tiktok") or "").strip()
            if not acct:
                return {"ok": False, "status": "failed", "error": f"missing_tiktok_mapping_for_{profile}"}
            kwargs["expect_account"] = acct
            raw_caption = str(job.get("caption") or "").strip() or self._load_post_json_caption(video_path, "tiktok")
            if raw_caption:
                single_line = re.sub(r"\s+", " ", raw_caption).strip()[:2200]
                kwargs["caption_file"] = self._write_caption_file(safe_cid, "tiktok", single_line)
        elif plat == "youtube":
            chan = str(pm.get("youtube") or "").strip()
            if not chan:
                return {"ok": False, "status": "failed", "error": f"missing_youtube_mapping_for_{profile}"}
            kwargs["expect_channel"] = chan
            title = str(job.get("title") or "").strip() or self._load_post_json_title(video_path)
            if title:
                kwargs["title"] = title
            caption = str(job.get("caption") or "").strip() or self._load_post_json_caption(video_path, "youtube")
            if caption:
                kwargs["caption_file"] = self._write_caption_file(safe_cid, "youtube", caption)
            thumbs = self._find_cover_thumbs(video_path)
            if thumbs:
                kwargs["thumbs"] = thumbs
        else:
            return {"ok": False, "status": "failed", "error": f"unsupported_platform_{plat}"}

        exec_job = dict(job)
        exec_job["profile"] = auth_profile
        res = self.executor(exec_job, **kwargs)
        if res.get("ok") and not res.get("url"):
            extracted = extract_published_url(res.get("output") or res.get("error") or "")
            if extracted:
                res["url"] = extracted
        return res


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
            # Create base tables first (idx_pub_jobs_media_scope depends on media_sha256 column on legacy DBs).
            for stmt in [s.strip() for s in PUBLISHING_SCHEMA_SQL.split(";") if s.strip()]:
                if "idx_pub_jobs_media_scope" in stmt:
                    continue
                conn.execute(stmt)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(publishing_jobs)").fetchall()}
            if "media_sha256" not in cols:
                conn.execute("ALTER TABLE publishing_jobs ADD COLUMN media_sha256 TEXT NOT NULL DEFAULT ''")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_pub_jobs_media_scope "
                "ON publishing_jobs(profile, platform, media_sha256, status)"
            )
        self.backfill_media_sha256()

    def backfill_media_sha256(self) -> dict[str, Any]:
        """
        Idempotent, backward-compatible backfill for legacy publishing_jobs rows missing media_sha256.
        - Never alters job status, attempts, URLs, timestamps, or unrelated rows.
        - Never invents hashes for missing files; reports them under `unresolved`.
        - Never triggers publishing or retries.
        """
        with self._immediate_tx() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM publishing_jobs").fetchone()[0])
            rows = [
                dict(r)
                for r in conn.execute(
                    """SELECT publishing_job_id, content_id, platform, profile, video_path, status
                       FROM publishing_jobs
                       WHERE media_sha256 IS NULL OR media_sha256 = ''"""
                ).fetchall()
            ]
        if not rows:
            return {
                "scanned": 0,
                "backfilled": 0,
                "unresolved_count": 0,
                "unresolved": [],
                "skipped_already_hashed": total,
            }

        cache: dict[str, str] = {}
        updates: list[tuple[str, str]] = []
        unresolved: list[dict[str, str]] = []
        for r in rows:
            vp = str(r.get("video_path") or "").strip()
            if not vp:
                unresolved.append(
                    {
                        "publishing_job_id": str(r["publishing_job_id"]),
                        "content_id": str(r["content_id"]),
                        "platform": str(r["platform"]),
                        "profile": str(r["profile"]),
                        "status": str(r["status"]),
                        "video_path": "",
                        "reason": "empty_video_path",
                    }
                )
                continue
            if vp not in cache:
                cache[vp] = compute_media_sha256(vp)
            digest = cache[vp]
            if digest:
                updates.append((digest, str(r["publishing_job_id"])))
            else:
                unresolved.append(
                    {
                        "publishing_job_id": str(r["publishing_job_id"]),
                        "content_id": str(r["content_id"]),
                        "platform": str(r["platform"]),
                        "profile": str(r["profile"]),
                        "status": str(r["status"]),
                        "video_path": vp,
                        "reason": "file_missing_or_unreadable",
                    }
                )

        backfilled = 0
        if updates:
            with self._immediate_tx() as conn:
                for digest, job_id in updates:
                    cur = conn.execute(
                        """UPDATE publishing_jobs
                           SET media_sha256 = ?
                           WHERE publishing_job_id = ?
                             AND (media_sha256 IS NULL OR media_sha256 = '')""",
                        (digest, job_id),
                    )
                    backfilled += cur.rowcount

        return {
            "scanned": len(rows),
            "backfilled": backfilled,
            "unresolved_count": len(unresolved),
            "unresolved": unresolved,
            "skipped_already_hashed": max(0, total - len(rows)),
        }

    def seed_historical_autopost_events(
        self,
        events_path: Path | str,
        queue_root: Path | str,
        *,
        allowlist: set[tuple[str, str, str]] | None = None,
    ) -> dict[str, Any]:
        """
        Explicit, one-time, idempotent seed importing verified legacy `auto_post_events.jsonl`
        records (`result == 'done'`) into `publishing_jobs` with `status='published'`.

        Safety guarantees:
        - NEVER runs automatically in `_init_db()` (must be invoked explicitly).
        - NEVER modifies `events_path` or any media file.
        - NEVER invokes `executor_fn` or any external platform API.
        - NEVER fabricates URLs or timestamps (uses only values present in the event).
        - Skips zero-byte files, missing files, and unsupported platforms.
        - Running repeatedly inserts 0 additional records.
        """
        ev_file = Path(events_path)
        qroot = Path(queue_root)
        if not ev_file.is_file():
            raise FileNotFoundError(f"auto_post_events file not found: {ev_file}")

        norm_allow: set[tuple[str, str, str]] | None = None
        if allowlist is not None:
            norm_allow = {
                (p.strip().lower(), _norm_platform(plat), fname.strip().lower())
                for p, plat, fname in allowlist
            }

        latest_by_pair: dict[tuple[str, str, str], dict[str, Any]] = {}
        for ln in ev_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                rec = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("result") != "done":
                continue
            prof = str(rec.get("profile") or "").strip()
            raw_plat = str(rec.get("platform") or rec.get("target") or "").strip()
            fname = str(rec.get("file") or "").strip()
            if not prof or not raw_plat or not fname:
                continue
            key = (prof.lower(), _norm_platform(raw_plat), fname.lower())
            if norm_allow is not None and key not in norm_allow:
                continue
            latest_by_pair[key] = rec

        imported: list[dict[str, str]] = []
        skipped: list[dict[str, str]] = []
        sha_cache: dict[str, str] = {}

        with self._immediate_tx() as conn:
            for (prof_l, norm_plat, fname_l), rec in sorted(latest_by_pair.items()):
                prof = str(rec.get("profile") or "").strip()
                fname = str(rec.get("file") or "").strip()
                if norm_plat not in SUPPORTED_PLATFORMS:
                    skipped.append(
                        {"profile": prof, "platform": norm_plat, "file": fname, "reason": "unsupported_platform"}
                    )
                    continue
                media_path = qroot / prof / fname
                if not media_path.is_file():
                    skipped.append(
                        {"profile": prof, "platform": norm_plat, "file": fname, "reason": "file_not_in_active_queue"}
                    )
                    continue
                if media_path.stat().st_size == 0:
                    skipped.append(
                        {"profile": prof, "platform": norm_plat, "file": fname, "reason": "zero_byte_file"}
                    )
                    continue
                mp_str = str(media_path)
                if mp_str not in sha_cache:
                    sha_cache[mp_str] = compute_media_sha256(mp_str)
                digest = sha_cache[mp_str]
                if not digest:
                    skipped.append(
                        {"profile": prof, "platform": norm_plat, "file": fname, "reason": "hash_failed"}
                    )
                    continue

                stem = Path(fname).stem
                content_id = f"legacy_autopost:{stem}"
                job_id = f"pub:{content_id}:{norm_plat}"
                dup = conn.execute(
                    """SELECT publishing_job_id FROM publishing_jobs
                       WHERE publishing_job_id = ?
                          OR (LOWER(TRIM(profile)) = ? AND LOWER(TRIM(platform)) = ? AND media_sha256 = ? AND status IN ('publishing','published','uncertain'))
                       LIMIT 1""",
                    (job_id, prof_l, norm_plat, digest),
                ).fetchone()
                if dup is not None:
                    skipped.append(
                        {
                            "profile": prof,
                            "platform": norm_plat,
                            "file": fname,
                            "reason": f"already_exists:{dup['publishing_job_id']}",
                        }
                    )
                    continue

                ev_at = str(rec.get("at") or "").strip()
                detail = str(rec.get("detail") or "").strip()
                pub_url = detail if detail.startswith(("http://", "https://")) else ""
                conn.execute(
                    """INSERT INTO publishing_jobs(
                           publishing_job_id, content_id, platform, profile, video_path, media_sha256,
                           status, attempt_count, published_url, error_message, created_at, updated_at, published_at
                       ) VALUES(?, ?, ?, ?, ?, ?, 'published', 1, ?, '', ?, ?, ?)""",
                    (job_id, content_id, norm_plat, prof, mp_str, digest, pub_url, ev_at, ev_at, ev_at),
                )
                imported.append(
                    {
                        "publishing_job_id": job_id,
                        "profile": prof,
                        "platform": norm_plat,
                        "file": fname,
                        "media_sha256": digest,
                        "published_at": ev_at,
                        "published_url": pub_url,
                    }
                )

        return {
            "imported_count": len(imported),
            "skipped_count": len(skipped),
            "imported": imported,
            "skipped": skipped,
        }

    def ensure_job(
        self,
        content_id: str,
        platform: str,
        *,
        profile: str = "",
        video_path: str = "",
        media_sha256: str = "",
    ) -> tuple[dict[str, Any], bool]:
        """Creates at most one publishing job per `(content_id, platform)`."""
        plat = _norm_platform(platform)
        if plat not in SUPPORTED_PLATFORMS:
            raise ValueError(f"Unsupported platform '{platform}'. Expected one of {SUPPORTED_PLATFORMS}")
        job_id = f"pub:{content_id}:{plat}"
        ts = _now_iso()
        digest = (media_sha256 or compute_media_sha256(video_path)).strip().lower()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO publishing_jobs(
                       publishing_job_id, content_id, platform, profile, video_path, media_sha256,
                       status, attempt_count, published_url, error_message, created_at, updated_at, published_at
                   ) VALUES(?, ?, ?, ?, ?, ?, 'pending', 0, '', '', ?, ?, '')""",
                (job_id, content_id, plat, profile, video_path, digest, ts, ts),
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
        digest = compute_media_sha256(video_path)
        job, _ = self.ensure_job(content_id, platform, profile=profile, video_path=video_path, media_sha256=digest)
        job_id = job["publishing_job_id"]
        eff_profile = str(profile or job.get("profile") or "")
        eff_plat = _norm_platform(platform)
        eff_digest = (digest or str(job.get("media_sha256") or "") or compute_media_sha256(job.get("video_path") or "")).strip().lower()
        with self._immediate_tx() as conn:
            if eff_digest:
                dup = conn.execute(
                    """SELECT publishing_job_id, content_id, status, published_url
                       FROM publishing_jobs
                       WHERE LOWER(TRIM(profile))=LOWER(TRIM(?))
                         AND LOWER(TRIM(platform))=LOWER(TRIM(?))
                         AND media_sha256=?
                         AND status IN ('publishing', 'published', 'uncertain')
                         AND publishing_job_id != ?
                       LIMIT 1""",
                    (eff_profile, eff_plat, eff_digest, job_id),
                ).fetchone()
                if dup is not None:
                    reason = f"duplicate_media_sha256:{eff_digest[:12]}:{dup['publishing_job_id']}"
                    conn.execute(
                        """UPDATE publishing_jobs
                           SET status='cancelled', media_sha256=?, error_message=?, updated_at=?
                           WHERE publishing_job_id=? AND status='pending'""",
                        (eff_digest, reason, _now_iso(), job_id),
                    )
                    row = conn.execute("SELECT * FROM publishing_jobs WHERE publishing_job_id=?", (job_id,)).fetchone()
                    return {
                        **dict(row),
                        "ok": False,
                        "skipped": True,
                        "duplicate_of": str(dup["publishing_job_id"]),
                    }
            cur = conn.execute(
                """UPDATE publishing_jobs
                   SET status='publishing', attempt_count=attempt_count+1,
                       media_sha256=CASE WHEN ?!='' THEN ? ELSE media_sha256 END,
                       updated_at=?
                   WHERE publishing_job_id=? AND status='pending'""",
                (eff_digest, eff_digest, _now_iso(), job_id),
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
        content_category: str = "",
        content_metadata: dict[str, Any] | None = None,
        destinations: dict[str, list[str]] | None = None,
        channel_topics: dict[str, list[str]] | None = None,
        enforce_route_guard: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """
        Publishes independently to every requested platform; one failure never erases others.
        When `enforce_route_guard=True` (or when `channel_topics` + `destinations` are provided),
        validates topic-to-destination compatibility via PublishingPolicyGuard BEFORE executing.
        """
        if enforce_route_guard or (channel_topics is not None and destinations is not None):
            from .publishing_guard import PublishingPolicyGuard

            verdict = PublishingPolicyGuard.validate(
                content_category=content_category,
                content_metadata=content_metadata,
                destination=destinations,
                channel_topic_mapping=channel_topics,
            )
            if not verdict["allowed"]:
                return {
                    _norm_platform(p): {
                        "status": "blocked",
                        "blocked": True,
                        "reason_code": verdict["reason_code"],
                        "error_message": verdict["detail"],
                        "publishing_job_id": "",
                    }
                    for p in platforms
                }
        results: dict[str, dict[str, Any]] = {}
        for plat in platforms:
            np = _norm_platform(plat)
            results[np] = self.execute_job(content_id, np, executor_fn, profile=profile, video_path=video_path)
        return results

    # ---------- M3 Reconciliation for stale `publishing` / `uncertain` jobs ----------

    def find_stale_publishing_jobs(self, stale_after_seconds: int = 3600, *, now: datetime | None = None) -> list[dict[str, Any]]:
        """Finds jobs stuck in `publishing` past `stale_after_seconds` without auto-failing them."""
        cur = now.astimezone(VN_TZ) if (now and now.tzinfo) else (now.replace(tzinfo=VN_TZ) if now else datetime.now(VN_TZ))
        out: list[dict[str, Any]] = []
        with self._immediate_tx() as conn:
            rows = conn.execute("SELECT * FROM publishing_jobs WHERE status IN ('publishing','uncertain') ORDER BY updated_at ASC").fetchall()
        for r in rows:
            d = dict(r)
            if d["status"] == "uncertain":
                out.append(d)
                continue
            try:
                upd = datetime.fromisoformat(d["updated_at"])
                if upd.tzinfo is None:
                    upd = upd.replace(tzinfo=VN_TZ)
                if (cur - upd).total_seconds() >= stale_after_seconds:
                    out.append(d)
            except ValueError:
                out.append(d)
        return out

    def get_job(self, publishing_job_id: str) -> dict[str, Any] | None:
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM publishing_jobs WHERE publishing_job_id=?", (publishing_job_id,)).fetchone()
        return dict(row) if row else None

    def reconcile_job(
        self,
        publishing_job_id: str,
        new_status: str,
        *,
        resolved_by: str,
        evidence_note: str,
        published_url: str = "",
        verification_source: str = "manual",
    ) -> dict[str, Any] | None:
        """
        Owner-facing, evidence-backed, audited reconciliation (M3):
        - `publishing -> uncertain`
        - `uncertain -> published|failed|pending` (requires non-empty evidence_note or published_url)
        """
        target = (new_status or "").strip().lower()
        note = str(evidence_note or "").strip()
        url = str(published_url or "").strip()
        if not resolved_by:
            raise ValueError("resolved_by is required for reconciliation")
        if target in ("published", "failed", "pending") and not (note or (target == "published" and url)):
            raise ValueError("evidence_note (or published_url for 'published') is required")
        ts = _now_iso()
        with self._immediate_tx() as conn:
            row = conn.execute("SELECT * FROM publishing_jobs WHERE publishing_job_id=?", (publishing_job_id,)).fetchone()
            if not row:
                return None
            old_status = str(row["status"])
            allowed = RECONCILE_ALLOWED_TRANSITIONS.get(old_status, frozenset())
            if target not in allowed:
                raise ValueError(f"Invalid reconciliation transition '{old_status}' -> '{target}'")
            conn.execute(
                """UPDATE publishing_jobs
                   SET status=?,
                       published_url=CASE WHEN ?!='' THEN ? ELSE published_url END,
                       published_at=CASE WHEN ?='published' THEN ? ELSE published_at END,
                       error_message=CASE WHEN ? IN ('published','pending') THEN '' ELSE ? END,
                       updated_at=?
                   WHERE publishing_job_id=? AND status=?""",
                (target, url, url, target, ts, target, note[:400], ts, publishing_job_id, old_status),
            )
            conn.execute(
                """INSERT INTO publishing_reconciliation_log(
                       publishing_job_id, content_id, platform, old_status, new_status,
                       published_url, verification_source, resolved_by, notes, resolved_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    publishing_job_id, row["content_id"], row["platform"], old_status, target,
                    url, verification_source, str(resolved_by), note[:500], ts,
                ),
            )
            updated = conn.execute("SELECT * FROM publishing_jobs WHERE publishing_job_id=?", (publishing_job_id,)).fetchone()
        return dict(updated)

    def list_reconciliation_log(self, publishing_job_id: str = "", limit: int = 50) -> list[dict[str, Any]]:
        with self._immediate_tx() as conn:
            if publishing_job_id:
                rows = conn.execute(
                    "SELECT * FROM publishing_reconciliation_log WHERE publishing_job_id=? ORDER BY id DESC LIMIT ?",
                    (publishing_job_id, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM publishing_reconciliation_log ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]
