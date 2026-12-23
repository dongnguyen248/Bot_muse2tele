# -*- coding: utf-8 -*-
"""
AI Community Discovery & Engagement Agents.
- Discovers relevant fitness discussions from permitted public sources (YouTube search via yt-dlp or manual ingest).
- Filters irrelevant content, scores relevance & discussion value, prevents duplicates.
- Always queues community comments for admin APPROVAL before publishing (manual workflow where APIs don't permit).
"""

from __future__ import annotations

import re
from typing import Any

from .policy_engine import PolicyEngine
from .reply_engine import ReplyEngine
from .storage import SocialStore, text_fingerprint

FITNESS_TOPICS: dict[str, re.Pattern[str]] = {
    "home_workout": re.compile(r"(home\s+workout|workout\s+at\s+home|tập tại nhà|bài tập tại nhà|no\s+equipment)", re.I),
    "weight_loss": re.compile(r"(weight\s+loss|lose\s+weight|belly\s+fat|fat\s+loss|giảm cân|giảm mỡ|đốt mỡ)", re.I),
    "beginner_fitness": re.compile(r"(beginner|just\s+starting|người mới|mới bắt đầu|simple\s+workout)", re.I),
    "bodyweight": re.compile(r"(bodyweight|calisthenics|squat|plank|push[- ]?up|glute\s+bridge|hít đất)", re.I),
    "cardio_hiit": re.compile(r"(cardio|hiit|walking|jogging|đi bộ|chạy bộ)", re.I),
    "strength_training": re.compile(r"(strength|core|glutes|abs|tăng cơ|cơ lõi)", re.I),
    "fitness_general": re.compile(r"(fitness|exercise|workout|healthy\s+lifestyle|routine|tập luyện|sức khỏe|thể dục)", re.I),
}

IRRELEVANT_RE = re.compile(r"(crypto|forex|nft|casino|gambling|betting|politics|chính trị|cá độ|vay tiền)", re.I)


def score_post_relevance(title: str, body: str = "") -> tuple[str, float, float]:
    """Returns (topic, relevance_score 0-10, discussion_value_score 0-10)."""
    text = f"{title} {body}".strip()
    if not text or IRRELEVANT_RE.search(text):
        return "", 0.0, 0.0
    matched: list[str] = []
    for topic, rx in FITNESS_TOPICS.items():
        if rx.search(text):
            matched.append(topic)
    if not matched:
        return "", 0.0, 0.0
    rel = min(10.0, 5.5 + 1.5 * len(matched))
    val = 5.0
    if "?" in text or re.search(r"\b(how|what|best|recommend|beginner|help|tips|nên|cách|gợi ý)\b", text, re.I):
        val += 3.0
    if len(text) >= 40:
        val += 1.0
    return matched[0], round(rel, 1), round(min(10.0, val), 1)


class CommunityDiscoveryAgent:
    """Finds and filters relevant public fitness discussions."""

    def __init__(self, store: SocialStore) -> None:
        self.store = store

    def ingest_posts(self, posts: list[dict[str, Any]], min_relevance: float = 5.5) -> list[dict[str, Any]]:
        """Filters, scores, deduplicates, and stores discovered posts."""
        saved: list[dict[str, Any]] = []
        for p in posts:
            url = str(p.get("url") or "").strip()
            title = str(p.get("title") or "").strip()
            body = str(p.get("body") or p.get("description") or "").strip()
            platform = str(p.get("platform") or "web").strip().lower()
            if not url or not title:
                continue
            topic, rel, val = score_post_relevance(title, body)
            if rel < min_relevance:
                continue
            pid, created = self.store.add_discovery_post(platform, url, title, body, topic, rel, val)
            if created:
                saved.append({
                    "id": pid, "platform": platform, "url": url,
                    "title": title, "topic": topic, "relevance_score": rel, "value_score": val,
                })
        return saved

    def discover_youtube(self, query: str = "beginner home workout tips", limit: int = 5) -> list[dict[str, Any]]:
        """Uses public yt-dlp ytsearch (no API key, no cookies, no private scraping)."""
        try:
            import yt_dlp
        except ImportError:
            return []
        opts = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "socket_timeout": 15,
        }
        raw: list[dict[str, Any]] = []
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
            for e in (info or {}).get("entries") or []:
                if not isinstance(e, dict):
                    continue
                vid = str(e.get("id") or "").strip()
                if not vid:
                    continue
                raw.append({
                    "platform": "youtube",
                    "url": f"https://www.youtube.com/watch?v={vid}",
                    "title": str(e.get("title") or ""),
                    "body": str(e.get("description") or ""),
                })
        except Exception:
            return []
        return self.ingest_posts(raw)


class CommunityEngagementAgent:
    """Drafts, deduplicates, checks policy, and queues third-party comments for admin approval."""

    def __init__(self, store: SocialStore, policy: PolicyEngine, reply_engine: ReplyEngine) -> None:
        self.store = store
        self.policy = policy
        self.reply_engine = reply_engine

    def draft_for_post(self, discovery_post_id: int, account_id: str, platform: str = "") -> dict[str, Any]:
        ok, why = self.policy.can_enqueue_engagement(account_id)
        if not ok:
            return {"ok": False, "reason": why}
        posts = [p for p in self.store.list_discovery_posts(limit=100) if p["id"] == discovery_post_id]
        if not posts:
            return {"ok": False, "reason": "discovery_post_not_found"}
        post = posts[0]
        target_platform = platform or post["platform"]
        gen = self.reply_engine.generate_community_comment(post["title"], post.get("body") or "")
        if not gen["comment_draft"]:
            return {"ok": False, "reason": f"skipped:{gen['skip_reason']}"}
        dh = text_fingerprint(gen["comment_draft"])
        if self.store.has_engagement_duplicate(account_id, post["external_url"], dh):
            return {"ok": False, "reason": "duplicate_target_or_comment"}
        eng_id = self.store.enqueue_engagement(
            discovery_post_id=post["id"],
            account_id=account_id,
            platform=target_platform,
            target_url=post["external_url"],
            comment_draft=gen["comment_draft"],
            quality_score=gen["quality_score"],
            publish_method="manual",  # third-party engagement always requires human approval / manual post
        )
        self.store.log_audit("community_agent", "enqueue_engagement", account_id, {"eng_id": eng_id, "url": post["external_url"]})
        return {"ok": True, "id": eng_id, "draft": gen["comment_draft"], "quality_score": gen["quality_score"]}

    def approve(self, eng_id: int, actor: str = "admin") -> dict[str, Any]:
        eng = self.store.get_engagement(eng_id)
        if not eng:
            return {"ok": False, "reason": "not_found"}
        # Never bypass third-party automation limits: mark manual_ready with copy-ready draft & URL
        self.store.update_engagement(eng_id, "manual_ready", publish_note="Approved — ready for manual posting on target platform")
        self.store.log_audit(actor, "approve_engagement", eng["account_id"], {"eng_id": eng_id, "url": eng["target_url"]})
        return {
            "ok": True,
            "id": eng_id,
            "status": "manual_ready",
            "target_url": eng["target_url"],
            "comment_draft": eng["comment_draft"],
        }

    def reject(self, eng_id: int, actor: str = "admin") -> dict[str, Any]:
        eng = self.store.get_engagement(eng_id)
        if not eng:
            return {"ok": False, "reason": "not_found"}
        self.store.update_engagement(eng_id, "rejected", publish_note="Rejected by admin")
        self.store.log_audit(actor, "reject_engagement", eng["account_id"], {"eng_id": eng_id})
        return {"ok": True, "id": eng_id, "status": "rejected"}
