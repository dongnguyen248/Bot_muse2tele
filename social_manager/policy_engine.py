# -*- coding: utf-8 -*-
"""Policy engine, global/per-account pause, safety limits, and honest platform capability matrix."""

from __future__ import annotations

from typing import Any

from .storage import SocialStore

AUTO_REPLY_MODES = (
    "DISABLED",
    "SUGGEST_ONLY",
    "APPROVAL_REQUIRED",
    "AUTO_REPLY_APPROVED_CATEGORIES",
)

COMMENT_CATEGORIES = (
    "positive_feedback",
    "general_question",
    "fitness_question",
    "workout_routine_request",
    "exercise_technique_question",
    "info_request",
    "negative_feedback",
    "complaint",
    "medical_or_injury",
    "spam",
    "scam",
    "dangerous_misinformation",
    "sensitive_harmful",
)

# Categories that ALWAYS require human approval or moderation — never auto-reply
ESCALATED_CATEGORIES = frozenset({
    "negative_feedback",
    "complaint",
    "medical_or_injury",
    "spam",
    "scam",
    "dangerous_misinformation",
    "sensitive_harmful",
})

LOW_RISK_CATEGORIES = frozenset({
    "positive_feedback",
    "general_question",
    "fitness_question",
    "workout_routine_request",
    "exercise_technique_question",
    "info_request",
})

# Honest platform capability matrix: never claim unsupported automation works
PLATFORM_CAPABILITIES: dict[str, dict[str, Any]] = {
    "fanpage": {
        "read_comments": "graph_api_if_token_else_manual",
        "auto_reply": "graph_api_if_token_else_manual",
        "community_comment": "manual_approval_required",
        "analytics": "stats_py_jsonl_and_optional_graph_api",
        "note": "Official Facebook Graph API (PAGE_ACCESS_TOKEN) supports Page comments/replies; otherwise drafts go to manual review.",
    },
    "fb_personal": {
        "read_comments": "manual_only",
        "auto_reply": "manual_only",
        "community_comment": "manual_only",
        "analytics": "manual_only",
        "note": "Meta does not provide a public API for personal profile comment automation; draft/approval workflow only.",
    },
    "youtube": {
        "read_comments": "data_api_v3_if_key_else_manual",
        "auto_reply": "oauth_required_else_manual",
        "community_comment": "manual_approval_required",
        "analytics": "stats_py_jsonl_and_optional_api",
        "note": "YouTube Data API v3 supports reading comments with API key; publishing replies requires OAuth2.",
    },
    "tiktok": {
        "read_comments": "manual_only",
        "auto_reply": "manual_only",
        "community_comment": "manual_only",
        "analytics": "stats_py_jsonl",
        "note": "TikTok does not expose general public comment-reply APIs for standard accounts; draft/approval workflow only.",
    },
}


class PolicyEngine:
    """Enforces global pause, per-account pause, reply modes, category safety, and rate limits."""

    def __init__(self, store: SocialStore) -> None:
        self.store = store

    def is_global_paused(self) -> bool:
        return bool(self.store.get_setting("global_paused", False))

    def pause_all(self, actor: str = "admin", reason: str = "") -> None:
        self.store.set_setting("global_paused", True)
        self.store.log_audit(actor, "pause_all", detail={"reason": reason})

    def resume_all(self, actor: str = "admin") -> None:
        self.store.set_setting("global_paused", False)
        self.store.log_audit(actor, "resume_all")

    def get_account_policy(self, account_id: str) -> dict[str, Any]:
        return self.store.get_policy(account_id) or self.store.upsert_policy(account_id)

    def pause_account(self, account_id: str, actor: str = "admin", reason: str = "") -> dict[str, Any]:
        pol = self.store.upsert_policy(account_id, paused=True)
        self.store.log_audit(actor, "pause_account", account_id, {"reason": reason})
        return pol

    def resume_account(self, account_id: str, actor: str = "admin") -> dict[str, Any]:
        pol = self.store.upsert_policy(account_id, paused=False)
        self.store.log_audit(actor, "resume_account", account_id)
        return pol

    def set_reply_mode(
        self,
        account_id: str,
        mode: str,
        approved_categories: list[str] | None = None,
        actor: str = "admin",
    ) -> dict[str, Any]:
        mode_up = mode.strip().upper()
        if mode_up not in AUTO_REPLY_MODES:
            raise ValueError(f"Invalid AUTO_REPLY_MODE: {mode}. Allowed: {', '.join(AUTO_REPLY_MODES)}")
        fields: dict[str, Any] = {"auto_reply_mode": mode_up}
        if approved_categories is not None:
            safe_cats = [c for c in approved_categories if c in LOW_RISK_CATEGORIES]
            fields["approved_categories"] = safe_cats
        pol = self.store.upsert_policy(account_id, **fields)
        self.store.log_audit(actor, "set_reply_mode", account_id, fields)
        return pol

    def can_automate_account(self, account_id: str) -> tuple[bool, str]:
        if self.is_global_paused():
            return False, "global_paused"
        pol = self.get_account_policy(account_id)
        if pol.get("paused"):
            return False, "account_paused"
        return True, ""

    def should_auto_reply(self, account_id: str, category: str) -> tuple[bool, str]:
        """Returns (auto_publish_allowed, reason). Escalated categories NEVER auto-reply."""
        ok, why = self.can_automate_account(account_id)
        if not ok:
            return False, why
        if category in ESCALATED_CATEGORIES:
            return False, f"escalated_category:{category}"
        pol = self.get_account_policy(account_id)
        mode = pol.get("auto_reply_mode", "APPROVAL_REQUIRED")
        if mode != "AUTO_REPLY_APPROVED_CATEGORIES":
            return False, f"mode:{mode}"
        if category not in (pol.get("approved_categories") or []):
            return False, f"category_not_approved:{category}"
        max_hr = int(pol.get("max_replies_per_hour") or 10)
        if self.store.count_recent_replies(account_id, 3600) >= max_hr:
            return False, f"rate_limit_hour:{max_hr}"
        return True, "approved_low_risk"

    def can_enqueue_engagement(self, account_id: str) -> tuple[bool, str]:
        ok, why = self.can_automate_account(account_id)
        if not ok:
            return False, why
        pol = self.get_account_policy(account_id)
        limit = int(pol.get("max_engagements_per_day") or 5)
        if self.store.count_engagements_today(account_id) >= limit:
            return False, f"engagement_daily_limit:{limit}"
        return True, ""
