# -*- coding: utf-8 -*-
"""
Autonomous Social Orchestrator.
Ties together AccountRegistry, PolicyEngine, ReplyEngine, CommunityDiscoveryAgent,
CommunityEngagementAgent, GrowthOptimizerAgent, AudienceIntelligenceAgent, and
persistent SQLite task queue (survives restarts, supports retry/cancel/global pause).
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any

from .account_registry import AccountRegistry
from .community import CommunityDiscoveryAgent, CommunityEngagementAgent
from .growth import AudienceIntelligenceAgent, GrowthOptimizerAgent
from .integrations import get_adapter
from .policy_engine import PolicyEngine
from .reply_engine import ReplyEngine
from .storage import SocialStore


class SocialOrchestrator:
    """Single entry point for autonomous account care, community engagement, and growth."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        social_data_dir: Path | str | None = None,
    ) -> None:
        self.store = SocialStore(db_path)
        self.registry = AccountRegistry(social_data_dir)
        self.policy = PolicyEngine(self.store)
        self.reply_engine = ReplyEngine()
        self.discovery = CommunityDiscoveryAgent(self.store)
        self.engagement = CommunityEngagementAgent(self.store, self.policy, self.reply_engine)
        self.growth = GrowthOptimizerAgent(social_data_dir)
        self.audience = AudienceIntelligenceAgent(self.store)

    # ---------- comment care workflow ----------

    def ingest_comment(
        self,
        account_id: str,
        platform: str,
        text: str,
        *,
        post_id: str = "",
        post_context: str = "",
        external_comment_id: str = "",
        author: str = "",
    ) -> dict[str, Any]:
        info = self.reply_engine.classify(text)
        cid, created = self.store.add_comment(
            account_id=account_id,
            platform=platform,
            text=text,
            post_id=post_id,
            post_context=post_context,
            external_comment_id=external_comment_id,
            author=author,
            language=info["language"],
            category=info["category"],
            sentiment=info["sentiment"],
            moderation_action=info["moderation_action"],
        )
        if not created:
            return {"ok": True, "comment_id": cid, "duplicate": True, "category": info["category"]}

        self.audience.update_from_comment(text, info["category"])
        pol = self.policy.get_account_policy(account_id)
        if pol.get("auto_reply_mode") == "DISABLED":
            self.store.log_audit("account_care", "comment_logged_disabled", account_id, {"comment_id": cid})
            return {"ok": True, "comment_id": cid, "duplicate": False, "category": info["category"], "reply_id": None}

        existing = {r["draft_hash"] for r in self.store.list_reply_queue(status="", account_id=account_id, limit=100)}
        gen = self.reply_engine.generate_reply(
            text,
            post_context=post_context,
            language=pol.get("language", "auto"),
            avoid_hashes=existing,
            variant_seed=cid,
        )
        auto_ok, reason = self.policy.should_auto_reply(account_id, info["category"])
        adapter = get_adapter(platform)
        can_pub, pub_why = adapter.can_publish_reply()

        reply_id = self.store.enqueue_reply(
            comment_id=cid,
            account_id=account_id,
            platform=platform,
            draft_text=gen["reply_text"],
            category=info["category"],
            requires_approval=not auto_ok,
            publish_method=pub_why if can_pub else "manual",
        )
        self.store.log_audit(
            "account_care",
            "reply_drafted",
            account_id,
            {"comment_id": cid, "reply_id": reply_id, "category": info["category"], "auto_eligible": auto_ok, "reason": reason},
        )

        # Auto-publish ONLY when policy approves low-risk category AND platform adapter supports it
        published = False
        publish_note = reason
        if auto_ok and can_pub:
            res = adapter.publish_reply(external_comment_id, gen["reply_text"])
            if res.get("ok"):
                self.store.update_reply(reply_id, "published", res.get("note", ""), published=True)
                self.store.set_comment_status(cid, "replied")
                published = True
                publish_note = res.get("note", "published")
            else:
                self.store.update_reply(reply_id, "pending", res.get("note", "publish failed"))
                publish_note = res.get("note", "publish failed")
        elif auto_ok and not can_pub:
            self.store.update_reply(reply_id, "manual_ready", pub_why)
            publish_note = pub_why

        return {
            "ok": True,
            "comment_id": cid,
            "reply_id": reply_id,
            "duplicate": False,
            "category": info["category"],
            "moderation_action": info["moderation_action"],
            "escalated": info["escalated"],
            "draft": gen["reply_text"],
            "published": published,
            "note": publish_note,
        }

    def approve_reply(self, reply_id: int, actor: str = "admin") -> dict[str, Any]:
        rep = self.store.get_reply(reply_id)
        if not rep:
            return {"ok": False, "reason": "not_found"}
        adapter = get_adapter(rep["platform"])
        comment = self.store.get_comment(rep["comment_id"]) or {}
        can_pub, pub_why = adapter.can_publish_reply()
        if can_pub:
            res = adapter.publish_reply(comment.get("external_comment_id") or "", rep["draft_text"])
            if res.get("ok"):
                self.store.update_reply(reply_id, "published", res.get("note", ""), published=True)
                self.store.set_comment_status(rep["comment_id"], "replied")
                self.store.log_audit(actor, "approve_publish_reply", rep["account_id"], {"reply_id": reply_id})
                return {"ok": True, "status": "published", "note": res.get("note", "")}
            self.store.update_reply(reply_id, "manual_ready", res.get("note", ""))
            return {"ok": True, "status": "manual_ready", "note": res.get("note", ""), "draft": rep["draft_text"]}
        self.store.update_reply(reply_id, "manual_ready", pub_why)
        self.store.set_comment_status(rep["comment_id"], "approved_manual")
        self.store.log_audit(actor, "approve_manual_reply", rep["account_id"], {"reply_id": reply_id, "note": pub_why})
        return {"ok": True, "status": "manual_ready", "note": pub_why, "draft": rep["draft_text"]}

    def reject_reply(self, reply_id: int, actor: str = "admin") -> dict[str, Any]:
        rep = self.store.get_reply(reply_id)
        if not rep:
            return {"ok": False, "reason": "not_found"}
        self.store.update_reply(reply_id, "rejected", "Rejected by admin")
        self.store.set_comment_status(rep["comment_id"], "ignored")
        self.store.log_audit(actor, "reject_reply", rep["account_id"], {"reply_id": reply_id})
        return {"ok": True, "status": "rejected"}

    # ---------- autonomous schedule & daily report ----------

    def overview_text(self) -> str:
        paused = "⏸ TẠM DỪNG TOÀN BỘ" if self.policy.is_global_paused() else "▶️ ĐANG BẬT"
        accounts = self.registry.list_accounts()
        unanswered = len(self.store.list_comments(status="unanswered", limit=200))
        pending_replies = len(self.store.list_reply_queue(status="pending", limit=200))
        pending_eng = len(self.store.list_engagement_queue(status="pending", limit=200))
        return (
            f"🤖 Social Manager — {paused}\n"
            f"• Tài khoản đang quản lý: {len(accounts)}\n"
            f"• Bình luận chưa trả lời: {unanswered}\n"
            f"• Gợi ý trả lời chờ duyệt: {pending_replies}\n"
            f"• Gợi ý tương tác cộng đồng chờ duyệt: {pending_eng}"
        )

    def daily_report_text(self) -> str:
        day = datetime.now().strftime("%Y-%m-%d")
        return "\n\n".join([
            f"📊 BÁO CÁO NGÀY {day}",
            self.overview_text(),
            self.growth.growth_report_text(),
            self.audience.insights_text(),
        ])

    def run_due_tasks(self, limit: int = 10) -> int:
        if self.policy.is_global_paused():
            return 0
        done = 0
        for task in self.store.due_tasks(limit=limit):
            tid = task["id"]
            ttype = task["task_type"]
            try:
                payload = json.loads(task.get("payload") or "{}")
            except ValueError:
                payload = {}
            try:
                if ttype == "discover_youtube":
                    self.discovery.discover_youtube(payload.get("query", "beginner home workout"), int(payload.get("limit", 5)))
                elif ttype == "daily_report":
                    self.store.set_setting("last_daily_report", self.daily_report_text())
                self.store.update_task(tid, "done")
                done += 1
            except Exception as exc:
                next_status = "failed" if task["attempts"] + 1 >= task["max_attempts"] else "pending"
                self.store.update_task(tid, next_status, last_error=str(exc), inc_attempt=True)
        return done
