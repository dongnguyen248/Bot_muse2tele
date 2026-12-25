# -*- coding: utf-8 -*-
"""
Phase 2.1 — Universal Publishing Policy Guard.

Single shared, deterministic, fail-closed topic-to-destination policy validator.
Reused by:
  - MasterDailyCoordinator
  - StageDOrchestratorLoop / UnifiedChannelManager.run_daily_cycle
  - PublishingManager / FoxProfilePublishingCallback
  - Legacy A1 / auto_review.py
  - Manual Telegram Review Card approval
  - Legacy auto_post.py

Design guarantees:
- Pure & side-effect free (never modifies post_map.json, A1, DB, or files).
- Never infers content category from profile name alone.
- Never silently maps life-philosophy -> daily-home-fit.
- Fails closed on missing topic, missing destination, unknown channel mapping,
  or unavailable policy data.
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_POST_MAP_PATH = ROOT_DIR / "social_post" / "data" / "post_map.json"

TOPIC_ALIASES: dict[str, set[str]] = {
    "fitness": {"fitness", "daily-home-fit"},
    "daily-home-fit": {"daily-home-fit", "fitness"},
    "life-philosophy": {"life-philosophy"},
}


def normalize_topic(raw: Any) -> str:
    """Normalizes topic/category string to kebab-case ASCII key."""
    text = str(raw or "").strip()
    if not text:
        return ""
    flat = unicodedata.normalize("NFKD", text.replace("đ", "d").replace("Đ", "D"))
    flat = "".join(c for c in flat if not unicodedata.combining(c)).lower()
    return "-".join(re.findall(r"[a-z0-9]+", flat))


def _compatible_keys(category_key: str) -> set[str]:
    return set(TOPIC_ALIASES.get(category_key, {category_key}))


def load_channel_topics(post_map_path: Path | str | None = None) -> tuple[dict[str, list[str]], str]:
    """
    Strictly read-only loader for `channel_topics` from `post_map.json`.
    Returns `(channel_topics_dict, error_reason)`. Empty error means loaded ok.
    """
    p = Path(post_map_path) if post_map_path is not None else DEFAULT_POST_MAP_PATH
    if not p.is_file():
        return {}, f"policy_file_not_found:{p.name}"
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {}, f"policy_parse_error:{type(exc).__name__}"
    if not isinstance(raw, dict):
        return {}, "policy_invalid_format"
    ch = raw.get("channel_topics")
    if not isinstance(ch, dict):
        return {}, "policy_missing_channel_topics"
    return {str(k): list(v) for k, v in ch.items() if isinstance(v, list)}, ""


class PublishingPolicyGuard:
    """Deterministic, fail-closed topic-to-destination compatibility validator."""

    @staticmethod
    def resolve_category(
        content_category: str = "",
        content_metadata: dict[str, Any] | None = None,
    ) -> str:
        """
        Extracts normalized category from explicit argument or metadata.
        NEVER infers category from a profile name alone.
        """
        meta = content_metadata or {}
        for candidate in (
            content_category,
            meta.get("category"),
            meta.get("topic"),
            meta.get("topic_label"),
        ):
            norm = normalize_topic(candidate)
            if norm:
                return norm
        return ""

    @classmethod
    def validate(
        cls,
        content_category: str = "",
        content_metadata: dict[str, Any] | None = None,
        destination: dict[str, Any] | str | None = None,
        channel_topic_mapping: dict[str, list[str]] | None = None,
    ) -> dict[str, Any]:
        """
        Validates whether publishing `content_category` to `destination` is permitted
        under `channel_topic_mapping`.

        `destination` may be:
          - dict `{platform: [channel_id, ...]}` (multi-destination)
          - dict `{"platform": p, "channel_id": id}` (single destination)
          - str `"platform:channel_id"` (single destination)

        Returns:
          {
            "allowed": bool,
            "status": "ALLOWED" | "BLOCKED",
            "reason_code": str,
            "detail": str,
            "resolved_category": str,
            "checked_destinations": list[str],
          }
        """
        def _block(code: str, detail: str, cat: str = "", checked: list[str] | None = None) -> dict[str, Any]:
            return {
                "allowed": False,
                "status": "BLOCKED",
                "reason_code": code,
                "detail": detail,
                "resolved_category": cat,
                "checked_destinations": checked or [],
            }

        cat_key = cls.resolve_category(content_category, content_metadata)
        if not cat_key:
            return _block("missing_topic", "Content topic/category is missing or empty (never inferred from profile).")

        if channel_topic_mapping is None or not isinstance(channel_topic_mapping, dict):
            return _block("policy_unavailable", "channel_topic_mapping is unavailable (fail closed).", cat_key)

        dest_keys: list[str] = []
        if isinstance(destination, str):
            s = destination.strip()
            if ":" in s:
                plat, cid = s.split(":", 1)
                if plat.strip() and cid.strip():
                    dest_keys.append(f"{plat.strip().lower()}:{cid.strip()}")
        elif isinstance(destination, dict):
            if "platform" in destination and ("channel_id" in destination or "destination" in destination):
                plat = str(destination.get("platform") or "").strip().lower()
                cid = str(destination.get("channel_id") or destination.get("destination") or "").strip()
                if plat and cid:
                    dest_keys.append(f"{plat}:{cid}")
            else:
                for plat, ids in destination.items():
                    p_norm = str(plat or "").strip().lower()
                    if isinstance(ids, str):
                        ids = [ids]
                    for cid in (ids or []):
                        c_norm = str(cid or "").strip()
                        if p_norm and c_norm:
                            dest_keys.append(f"{p_norm}:{c_norm}")

        if not dest_keys:
            return _block("missing_destination", "No valid destination platform/channel_id supplied.", cat_key)

        compat = _compatible_keys(cat_key)
        # Case-insensitive lookup copy for channel_topic_mapping keys
        norm_map = {
            f"{k.split(':', 1)[0].strip().lower()}:{k.split(':', 1)[1].strip()}"
            if ":" in str(k) else str(k).strip().lower(): v
            for k, v in channel_topic_mapping.items()
        }

        unknown: list[str] = []
        mismatches: list[str] = []
        for dk in dest_keys:
            allowed_raw = norm_map.get(dk)
            if not isinstance(allowed_raw, list) or not allowed_raw:
                unknown.append(dk)
                continue
            allowed = {normalize_topic(t) for t in allowed_raw if normalize_topic(t)}
            if not allowed:
                unknown.append(dk)
                continue
            if not (compat & allowed):
                mismatches.append(f"{dk}:category={cat_key} not in allowed={sorted(allowed)}")

        if unknown:
            return _block(
                "unknown_channel_mapping",
                f"Missing channel_topics mapping for: {', '.join(unknown)}",
                cat_key,
                dest_keys,
            )
        if mismatches:
            return _block(
                "topic_route_mismatch",
                "Route topic mismatch: " + "; ".join(mismatches),
                cat_key,
                dest_keys,
            )

        return {
            "allowed": True,
            "status": "ALLOWED",
            "reason_code": "routes_compatible",
            "detail": f"Category '{cat_key}' compatible with all {len(dest_keys)} destination(s).",
            "resolved_category": cat_key,
            "checked_destinations": dest_keys,
        }
