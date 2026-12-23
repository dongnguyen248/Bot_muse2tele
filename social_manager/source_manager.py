# -*- coding: utf-8 -*-
"""
PR6 — Reference Source Management & Multi-Level Deduplication with SSRF Protection.

Design guarantees:
- Reuses existing `social_manager.db` (SQLite WAL mode, `busy_timeout=15000` before `WAL`).
- Strictly additive schema (`reference_sources`, `reference_source_usage`).
- Preserves existing `/nguon` user experience while adding:
  - Level 1: URL normalization (lowercase host, strip tracking params/fragment, normalize slashes).
  - Level 2: Platform content ID extraction (YouTube, TikTok, Facebook).
  - Level 3: Safe SSRF-guarded canonical URL redirect resolution (optional).
  - Level 4: Structured metadata storage (never falsely deduplicates unrelated videos).
- Atomic `BEGIN IMMEDIATE` insertion with DB-level unique constraints (zero concurrent duplicates).
- Soft-delete (`source_status='inactive'`) preserves historical usage records.
- Never invents missing metadata.
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import re
import socket
import sqlite3
import ssl
import threading
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")
DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "social_manager.db"

TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "fbclid", "gclid", "dclid", "msclkid", "mc_cid", "mc_eid",
    "si", "feature", "ref", "ref_src", "ref_url", "igsh", "igshid",
    "_r", "_t", "is_from_webapp", "sender_device", "sender_web_id",
    "share_app_id", "share_author_id", "share_link_id", "u_code",
})

KEEP_PARAMS_BY_PLATFORM: dict[str, frozenset[str]] = {
    "youtube": frozenset({"v", "list", "t"}),
    "facebook": frozenset({"v", "story_fbid", "id", "fbid", "set"}),
    "tiktok": frozenset(),
}

ALLOWED_SCHEMES = frozenset({"http", "https"})
ALLOWED_PORTS = frozenset({80, 443})
SHORT_DOMAINS = frozenset({"vm.tiktok.com", "vt.tiktok.com", "fb.watch"})
MAX_REDIRECTS = 3
MAX_FETCH_BYTES = 64 * 1024
DEFAULT_TIMEOUT = 5.0

SOURCE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS reference_sources (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    original_url TEXT NOT NULL,
    normalized_url TEXT NOT NULL UNIQUE,
    canonical_url TEXT NOT NULL DEFAULT '',
    platform_content_id TEXT,
    title TEXT NOT NULL DEFAULT '',
    creator TEXT NOT NULL DEFAULT '',
    thumbnail_url TEXT NOT NULL DEFAULT '',
    duration INTEGER,
    source_status TEXT NOT NULL DEFAULT 'active',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_ref_sources_platform_cid
    ON reference_sources(platform, platform_content_id)
    WHERE platform_content_id IS NOT NULL AND platform_content_id != '';
CREATE INDEX IF NOT EXISTS idx_ref_sources_status ON reference_sources(source_status, platform);

CREATE TABLE IF NOT EXISTS reference_source_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id INTEGER NOT NULL,
    content_job_id TEXT NOT NULL,
    generated_content_id TEXT NOT NULL DEFAULT '',
    used_at TEXT NOT NULL,
    UNIQUE(source_id, content_job_id),
    FOREIGN KEY(source_id) REFERENCES reference_sources(id)
);
CREATE INDEX IF NOT EXISTS idx_ref_usage_source ON reference_source_usage(source_id, used_at DESC);
"""


def _now_iso() -> str:
    return datetime.now(VN_TZ).isoformat(timespec="seconds")


def detect_platform(url: str) -> str:
    try:
        host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    except ValueError:
        return "web"
    if host in ("youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com") or host.endswith(".youtube.com"):
        return "youtube"
    if host in ("tiktok.com", "www.tiktok.com", "m.tiktok.com", "vm.tiktok.com", "vt.tiktok.com") or host.endswith(".tiktok.com"):
        return "tiktok"
    if host in ("facebook.com", "www.facebook.com", "m.facebook.com", "fb.watch", "web.facebook.com") or host.endswith(".facebook.com"):
        return "facebook"
    return "web"


def _is_forbidden_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_forbidden_ip(ip_obj.ipv4_mapped)
    return (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    )


def is_short_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlparse(url or "").hostname or "").lower()
    except ValueError:
        return False
    return host in SHORT_DOMAINS


def _resolve_and_validate_ips(host: str, port: int) -> tuple[list[str], str]:
    """Resolves DNS once and validates EVERY returned IP (including IPv4-mapped IPv6)."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return [], "dns_resolution_failed"
    ips: list[str] = []
    for info in infos:
        addr = info[4][0]
        try:
            ip_obj = ipaddress.ip_address(addr)
        except ValueError:
            continue
        if _is_forbidden_ip(ip_obj):
            return [], "ssrf_resolved_private_ip_blocked"
        if addr not in ips:
            ips.append(addr)
    if not ips:
        return [], "dns_resolution_empty"
    return ips, ""


def validate_safe_url(url: str, *, resolve_dns: bool = False) -> tuple[bool, str]:
    """
    Validates a URL against SSRF risks.
    Rejects non-http(s) schemes, embedded credentials, localhost, private/loopback/reserved IPs.
    """
    raw = (url or "").strip()
    if not raw or len(raw) > 2048:
        return False, "invalid_url_empty_or_too_long"
    try:
        parsed = urllib.parse.urlparse(raw)
    except ValueError:
        return False, "invalid_url_parse_error"
    if parsed.scheme.lower() not in ALLOWED_SCHEMES:
        return False, f"unsupported_scheme:{parsed.scheme or 'none'}"
    if parsed.username or parsed.password:
        return False, "credentials_in_url_forbidden"
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "missing_hostname"
    try:
        port = parsed.port
    except ValueError:
        return False, "invalid_port"
    if port is not None and port not in ALLOWED_PORTS:
        return False, f"unsafe_port:{port}"
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        return False, "ssrf_localhost_blocked"
    # Check direct IP literal
    try:
        ip_obj = ipaddress.ip_address(host.strip("[]"))
        if _is_forbidden_ip(ip_obj):
            return False, "ssrf_private_ip_blocked"
        return True, ""
    except ValueError:
        pass
    if resolve_dns:
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return False, "dns_resolution_failed"
        for info in infos:
            addr = info[4][0]
            try:
                ip_obj = ipaddress.ip_address(addr)
                if _is_forbidden_ip(ip_obj):
                    return False, "ssrf_resolved_private_ip_blocked"
            except ValueError:
                continue
    return True, ""


def extract_platform_content_id(url: str, platform: str | None = None) -> str:
    """Extracts stable video/content ID for YouTube, TikTok, and Facebook URL variants."""
    plat = platform or detect_platform(url)
    try:
        parsed = urllib.parse.urlparse(url or "")
    except ValueError:
        return ""
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    qs = urllib.parse.parse_qs(parsed.query)

    if plat == "youtube":
        if host == "youtu.be":
            m = re.match(r"^/([A-Za-z0-9_-]{6,20})", path)
            return m.group(1) if m else ""
        if "v" in qs and qs["v"]:
            vid = qs["v"][0].strip()
            if re.fullmatch(r"[A-Za-z0-9_-]{6,20}", vid):
                return vid
        m = re.match(r"^/(?:shorts|embed|live|v)/([A-Za-z0-9_-]{6,20})", path)
        return m.group(1) if m else ""

    if plat == "tiktok":
        m = re.search(r"/(?:video|v)/(\d{8,25})", path)
        return m.group(1) if m else ""

    if plat == "facebook":
        for key in ("v", "story_fbid", "fbid"):
            if key in qs and qs[key]:
                val = qs[key][0].strip()
                if re.fullmatch(r"\d{6,25}", val):
                    return val
        m = re.search(r"/(?:reel|reels|videos|posts)/(\d{6,25})", path)
        if m:
            return m.group(1)
        m = re.search(r"/videos/[^/]+/(\d{6,25})", path)
        return m.group(1) if m else ""

    return ""


def normalize_url(url: str) -> str:
    """
    Level 1 normalization:
    - Lowercase scheme & hostname, strip default ports (:80, :443).
    - Drop fragment and tracking parameters (utm_*, fbclid, gclid, si, etc.).
    - Normalize trailing slashes (except root '/').
    - Canonicalize YouTube/TikTok/Facebook video URLs when platform_content_id is known.
    """
    parsed = urllib.parse.urlparse((url or "").strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None
    netloc = f"{host}:{port}" if port else host

    plat = detect_platform(url)
    cid = extract_platform_content_id(url, plat)
    if plat == "youtube" and cid:
        return f"https://www.youtube.com/watch?v={cid}"
    if plat == "tiktok" and cid:
        return f"https://www.tiktok.com/video/{cid}"
    if plat == "facebook" and cid:
        return f"https://www.facebook.com/watch/?v={cid}"

    # Generic normalization
    if host.startswith("m."):
        netloc = netloc[2:]
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=False)
    allow = KEEP_PARAMS_BY_PLATFORM.get(plat)
    filtered = []
    for k, v in pairs:
        kl = k.lower()
        if kl in TRACKING_PARAMS or kl.startswith("utm_"):
            continue
        if allow is not None and allow and kl not in allow:
            continue
        filtered.append((k, v))
    filtered.sort()
    query = urllib.parse.urlencode(filtered, doseq=True)
    return urllib.parse.urlunparse((scheme, netloc, path, "", query, ""))


def _pinned_head_request(url: str, *, timeout: float = DEFAULT_TIMEOUT) -> tuple[int, str, str]:
    """
    Performs ONE HTTP/HTTPS HEAD request connecting directly to the validated pinned IP
    (eliminating DNS rebinding TOCTOU) while preserving Host header and TLS SNI.
    Returns `(status_code, location_header, error)`.
    """
    parsed = urllib.parse.urlparse(url)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    port = parsed.port or (443 if scheme == "https" else 80)
    ips, err = _resolve_and_validate_ips(host, port)
    if err or not ips:
        return 0, "", err or "dns_resolution_failed"
    pinned_ip = ips[0]
    path = parsed.path or "/"
    if parsed.query:
        path = f"{path}?{parsed.query}"

    conn: http.client.HTTPConnection | None = None
    try:
        if scheme == "https":
            ctx = ssl.create_default_context()
            raw_sock = socket.create_connection((pinned_ip, port), timeout=timeout)
            try:
                tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
            except Exception:
                raw_sock.close()
                raise
            conn = http.client.HTTPSConnection(host, port=port, timeout=timeout, context=ctx)
            conn.sock = tls_sock
        else:
            raw_sock = socket.create_connection((pinned_ip, port), timeout=timeout)
            conn = http.client.HTTPConnection(host, port=port, timeout=timeout)
            conn.sock = raw_sock
        conn.request("HEAD", path, headers={"Host": host, "User-Agent": "Muse2Tele/1.0", "Connection": "close"})
        resp = conn.getresponse()
        _ = resp.read(MAX_FETCH_BYTES)
        location = str(resp.getheader("Location") or "")
        return int(resp.status), location, ""
    except Exception as exc:
        return 0, "", str(exc)[:160]
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def safe_resolve_canonical_url(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    fetch_fn: Any = None,
) -> tuple[str, str]:
    """
    Level 3 SSRF-safe redirect resolution using pinned-IP connections (M1).
    Validates every redirect hop, caps redirects (3), timeout, and response size (64KB).
    `fetch_fn` allows deterministic unit testing without real network calls.
    """
    current = (url or "").strip()
    fetcher = fetch_fn or (lambda u: _pinned_head_request(u, timeout=timeout))
    for hop in range(MAX_REDIRECTS + 1):
        ok, why = validate_safe_url(current, resolve_dns=False)
        if not ok:
            return "", why
        status, location, err = fetcher(current)
        if err:
            return "", err
        if status in (301, 302, 303, 307, 308) and location:
            if hop >= MAX_REDIRECTS:
                return "", "too_many_redirects"
            next_url = urllib.parse.urljoin(current, location)
            n_ok, n_why = validate_safe_url(next_url, resolve_dns=False)
            if not n_ok:
                return "", f"unsafe_redirect:{n_why}"
            current = next_url
            continue
        return normalize_url(current), ""
    return "", "too_many_redirects"


class SourceManager:
    """Persistent, deduplicated reference source store sharing `social_manager.db`."""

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
        with self._immediate_tx() as conn:
            for stmt in [s.strip() for s in SOURCE_SCHEMA_SQL.split(";") if s.strip()]:
                conn.execute(stmt)

    def _decode(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if not row:
            return None
        d = dict(row)
        try:
            d["metadata"] = json.loads(d.pop("metadata_json") or "{}")
        except (TypeError, ValueError):
            d["metadata"] = {}
        return d

    def _find_duplicate_locked(
        self,
        conn: sqlite3.Connection,
        *,
        norm_url: str,
        canonical_url: str,
        platform: str,
        content_id: str,
    ) -> tuple[dict[str, Any] | None, str]:
        if content_id:
            row = conn.execute(
                "SELECT * FROM reference_sources WHERE platform=? AND platform_content_id=? LIMIT 1",
                (platform, content_id),
            ).fetchone()
            if row:
                return self._decode(row), f"same_platform_content_id:{platform}:{content_id}"
        row = conn.execute(
            "SELECT * FROM reference_sources WHERE normalized_url=? LIMIT 1",
            (norm_url,),
        ).fetchone()
        if row:
            return self._decode(row), "same_normalized_url"
        if canonical_url:
            row = conn.execute(
                "SELECT * FROM reference_sources WHERE canonical_url=? OR normalized_url=? LIMIT 1",
                (canonical_url, canonical_url),
            ).fetchone()
            if row:
                return self._decode(row), "same_canonical_url"
        return None, ""

    def check_duplicate(self, url: str, *, canonical_url: str = "") -> dict[str, Any]:
        """Dry-run duplicate check without inserting."""
        ok, why = validate_safe_url(url)
        if not ok:
            return {"valid": False, "error": why, "duplicate": False, "source": None, "reason": ""}
        plat = detect_platform(url)
        norm = normalize_url(url)
        cid = extract_platform_content_id(url, plat)
        can = normalize_url(canonical_url) if canonical_url else ""
        with self._immediate_tx() as conn:
            dup, reason = self._find_duplicate_locked(conn, norm_url=norm, canonical_url=can, platform=plat, content_id=cid)
        return {
            "valid": True,
            "error": "",
            "platform": plat,
            "normalized_url": norm,
            "platform_content_id": cid,
            "duplicate": dup is not None,
            "source": dup,
            "reason": reason,
        }

    def add_source(
        self,
        url: str,
        *,
        canonical_url: str = "",
        title: str = "",
        creator: str = "",
        thumbnail_url: str = "",
        duration: int | None = None,
        metadata: dict[str, Any] | None = None,
        resolve_redirects: bool = False,
        fetch_fn: Any = None,
    ) -> dict[str, Any]:
        """
        Atomically validates, normalizes, checks duplicates across Levels 1-3,
        and inserts a new reference source. Never inserts duplicates under concurrency.
        For known short domains (`vm.tiktok.com`, `vt.tiktok.com`, `fb.watch`),
        resolves safely via pinned-IP redirect resolution; if unavailable, returns
        `status="needs_manual_resolution"` instead of silently inserting an unresolved URL (M2).
        """
        ok, why = validate_safe_url(url)
        if not ok:
            return {"ok": False, "created": False, "status": "rejected", "error": why, "source": None, "reason": why}
        plat = detect_platform(url)
        norm = normalize_url(url)
        cid = extract_platform_content_id(url, plat)
        can = normalize_url(canonical_url) if canonical_url else ""
        if (resolve_redirects or is_short_url(url)) and not can:
            resolved, r_err = safe_resolve_canonical_url(url, fetch_fn=fetch_fn)
            if resolved:
                can = resolved
                r_plat = detect_platform(resolved)
                r_cid = extract_platform_content_id(resolved, r_plat)
                if r_cid:
                    plat = r_plat
                    cid = r_cid
                    norm = normalize_url(resolved)
            elif is_short_url(url):
                return {
                    "ok": False,
                    "created": False,
                    "status": "needs_manual_resolution",
                    "error": r_err or "short_url_resolution_unavailable",
                    "source": None,
                    "reason": "needs_manual_resolution",
                }
        ts = _now_iso()

        with self._immediate_tx() as conn:
            dup, reason = self._find_duplicate_locked(conn, norm_url=norm, canonical_url=can, platform=plat, content_id=cid)
            if dup:
                return {"ok": True, "created": False, "error": "", "source": dup, "reason": reason}
            cur = conn.execute(
                """INSERT INTO reference_sources(
                       platform, original_url, normalized_url, canonical_url, platform_content_id,
                       title, creator, thumbnail_url, duration, source_status,
                       metadata_json, created_at, updated_at
                   ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)""",
                (
                    plat,
                    url.strip(),
                    norm,
                    can,
                    cid or None,
                    str(title or "")[:300],
                    str(creator or "")[:200],
                    str(thumbnail_url or "")[:500],
                    int(duration) if duration is not None else None,
                    json.dumps(metadata or {}, ensure_ascii=False),
                    ts,
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM reference_sources WHERE id=?", (cur.lastrowid,)).fetchone()
        return {"ok": True, "created": True, "error": "", "source": self._decode(row), "reason": "inserted"}

    def list_sources(self, *, platform: str = "", include_inactive: bool = False, limit: int = 50) -> list[dict[str, Any]]:
        clauses, params = [], []
        if platform:
            clauses.append("platform = ?")
            params.append(platform.strip().lower())
        if not include_inactive:
            clauses.append("source_status = 'active'")
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._immediate_tx() as conn:
            rows = conn.execute(f"SELECT * FROM reference_sources {where} ORDER BY id DESC LIMIT ?", params).fetchall()
        return [self._decode(r) for r in rows if r]

    def deactivate_source(self, source_id: int) -> dict[str, Any] | None:
        """Soft-delete preserving historical usage records."""
        with self._immediate_tx() as conn:
            conn.execute(
                "UPDATE reference_sources SET source_status='inactive', updated_at=? WHERE id=?",
                (_now_iso(), int(source_id)),
            )
            row = conn.execute("SELECT * FROM reference_sources WHERE id=?", (int(source_id),)).fetchone()
        return self._decode(row)

    def record_usage(self, source_id: int, content_job_id: str, generated_content_id: str = "") -> tuple[int, bool]:
        """Tracks source usage per content job (prevents duplicate selection within the same job)."""
        ts = _now_iso()
        with self._immediate_tx() as conn:
            cur = conn.execute(
                """INSERT OR IGNORE INTO reference_source_usage(
                       source_id, content_job_id, generated_content_id, used_at
                   ) VALUES(?, ?, ?, ?)""",
                (int(source_id), str(content_job_id), str(generated_content_id), ts),
            )
            if cur.rowcount == 1:
                return int(cur.lastrowid), True
            row = conn.execute(
                "SELECT id FROM reference_source_usage WHERE source_id=? AND content_job_id=?",
                (int(source_id), str(content_job_id)),
            ).fetchone()
            return int(row["id"]), False

    def list_usage(self, source_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
        with self._immediate_tx() as conn:
            if source_id is not None:
                rows = conn.execute(
                    "SELECT * FROM reference_source_usage WHERE source_id=? ORDER BY id DESC LIMIT ?",
                    (int(source_id), limit),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM reference_source_usage ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def pick_next_source(self, platform: str = "") -> dict[str, Any] | None:
        """Selects the least-used active source (oldest tie-break) to promote diversity."""
        clauses = ["s.source_status = 'active'"]
        params: list[Any] = []
        if platform:
            clauses.append("s.platform = ?")
            params.append(platform.strip().lower())
        where = "WHERE " + " AND ".join(clauses)
        with self._immediate_tx() as conn:
            row = conn.execute(
                f"""SELECT s.*, COUNT(u.id) AS usage_count
                    FROM reference_sources s
                    LEFT JOIN reference_source_usage u ON u.source_id = s.id
                    {where}
                    GROUP BY s.id
                    ORDER BY usage_count ASC, s.id ASC
                    LIMIT 1""",
                params,
            ).fetchone()
        return self._decode(row)

    def stats(self) -> dict[str, Any]:
        with self._immediate_tx() as conn:
            total = conn.execute("SELECT COUNT(*) FROM reference_sources").fetchone()[0]
            active = conn.execute("SELECT COUNT(*) FROM reference_sources WHERE source_status='active'").fetchone()[0]
            inactive = total - active
            by_plat = {
                r[0]: r[1]
                for r in conn.execute("SELECT platform, COUNT(*) FROM reference_sources GROUP BY platform").fetchall()
            }
            usage_total = conn.execute("SELECT COUNT(*) FROM reference_source_usage").fetchone()[0]
        return {
            "total": total,
            "active": active,
            "inactive": inactive,
            "by_platform": by_plat,
            "total_usages": usage_total,
        }


def format_added_response(source: dict[str, Any]) -> str:
    title = source.get("title") or "(title unavailable)"
    return (
        f"SUCCESS: Reference source added.\n"
        f"• Source ID: #{source['id']}\n"
        f"• Title: {title}\n"
        f"• Platform: {source['platform']}"
    )


def format_duplicate_response(source: dict[str, Any], reason: str) -> str:
    title = source.get("title") or "(title unavailable)"
    return (
        f"WARNING: Source already exists.\n"
        f"• Source ID: #{source['id']}\n"
        f"• Title: {title}\n"
        f"• Platform: {source['platform']}\n"
        f"• Added: {source['created_at']}\n"
        f"• Status: {source['source_status']}\n"
        f"• Reason: {reason}"
    )
