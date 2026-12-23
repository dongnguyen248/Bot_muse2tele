# -*- coding: utf-8 -*-
"""
Telegram command handlers & inline approval keyboards for social_manager.
Plugs cleanly into the existing Muse2Tele Telegram Bot (no second bot created!).
"""

from __future__ import annotations

import html
from typing import Any, Callable

from .orchestrator import SocialOrchestrator

SOCIAL_COMMANDS = [
    ("social", "Tổng quan Social Manager & chăm sóc tài khoản"),
    ("accounts", "Danh sách tất cả tài khoản đang quản lý"),
    ("account_status", "Tình trạng sức khỏe & chính sách tài khoản"),
    ("pause_account", "Tạm dừng 1 tài khoản (/pause_account <id>)"),
    ("resume_account", "Bật lại 1 tài khoản (/resume_account <id>)"),
    ("pause_all", "Tạm dừng toàn bộ tự động hóa social"),
    ("resume_all", "Bật lại tự động hóa social"),
    ("comments", "Xem bình luận gần đây"),
    ("unanswered", "Xem bình luận chưa trả lời"),
    ("reply_queue", "Xem hàng đợi gợi ý trả lời chờ duyệt"),
    ("approve_reply", "Duyệt trả lời (/approve_reply <id>)"),
    ("reject_reply", "Từ chối trả lời (/reject_reply <id>)"),
    ("auto_reply_settings", "Cấu hình AUTO_REPLY_MODE theo tài khoản"),
    ("fitness_discovery", "Tìm thảo luận fitness mới (/fitness_discovery [từ khóa])"),
    ("engagement_queue", "Xem bài cộng đồng gợi ý tương tác"),
    ("generate_comment", "Tạo nháp bình luận (/generate_comment <post_id> <account_id>)"),
    ("approve_comment", "Duyệt bình luận cộng đồng (/approve_comment <id>)"),
    ("reject_comment", "Từ chối bình luận cộng đồng (/reject_comment <id>)"),
    ("engagement_status", "Xem thống kê tương tác cộng đồng"),
    ("analytics", "Xem số liệu thật từ stats.py"),
    ("growth_report", "Báo cáo tăng trưởng & khuyến nghị"),
    ("top_content", "Top nội dung hiệu quả nhất"),
    ("content_insights", "Gợi ý chiến lược nội dung"),
    ("audience_insights", "Phân tích nhu cầu & FAQ khán giả"),
    ("daily_report", "Tạo báo cáo tổng hợp hằng ngày"),
]

CALLBACK_PREFIX = "sm:"


def register_telegram_handlers(
    bot: Any,
    orch: SocialOrchestrator,
    is_admin_fn: Callable[[Any], bool],
    types_mod: Any,
    *,
    include_analytics_legacy: bool = True,
) -> None:
    """Attach all /social, comment, community, and analytics commands to an existing TeleBot instance."""

    def _guard(m: Any) -> bool:
        if not is_admin_fn(m.from_user):
            bot.reply_to(m, "Chỉ admin mới dùng được lệnh Social Manager.")
            return False
        return True

    def _arg(m: Any) -> str:
        return (m.text or "").partition(" ")[2].strip()

    @bot.message_handler(commands=["social"])
    def _social(m: Any) -> None:
        if _guard(m):
            bot.reply_to(m, html.escape(orch.overview_text()), parse_mode="HTML")

    @bot.message_handler(commands=["accounts", "account_status"])
    def _accounts(m: Any) -> None:
        if not _guard(m):
            return
        accs = orch.registry.list_accounts()
        if not accs:
            bot.reply_to(m, "Chưa tìm thấy tài khoản nào trong post_map.json / fb_personal.json.")
            return
        lines = []
        for a in accs:
            pol = orch.policy.get_account_policy(a["account_id"])
            st = "⏸ paused" if pol["paused"] else "▶️ active"
            cd = f" | cooldown: {a['cooldown']}" if a["cooldown"] else ""
            lines.append(
                f"• <code>{html.escape(a['account_id'])}</code> — {html.escape(a['handle'])} [{st}, mode={pol['auto_reply_mode']}{html.escape(cd)}]"
            )
        bot.reply_to(m, "\n".join(lines)[:3900], parse_mode="HTML")

    @bot.message_handler(commands=["pause_account"])
    def _pause_acc(m: Any) -> None:
        if not _guard(m):
            return
        aid = _arg(m)
        if not aid:
            bot.reply_to(m, "Cú pháp: <code>/pause_account &lt;account_id&gt;</code>", parse_mode="HTML")
            return
        orch.policy.pause_account(aid, actor=str(m.from_user.id))
        bot.reply_to(m, f"⏸ Đã tạm dừng tài khoản <code>{html.escape(aid)}</code>.", parse_mode="HTML")

    @bot.message_handler(commands=["resume_account"])
    def _resume_acc(m: Any) -> None:
        if not _guard(m):
            return
        aid = _arg(m)
        if not aid:
            bot.reply_to(m, "Cú pháp: <code>/resume_account &lt;account_id&gt;</code>", parse_mode="HTML")
            return
        orch.policy.resume_account(aid, actor=str(m.from_user.id))
        bot.reply_to(m, f"▶️ Đã bật lại tài khoản <code>{html.escape(aid)}</code>.", parse_mode="HTML")

    @bot.message_handler(commands=["pause_all"])
    def _pause_all(m: Any) -> None:
        if _guard(m):
            orch.policy.pause_all(actor=str(m.from_user.id))
            bot.reply_to(m, "⏸ Đã tạm dừng TOÀN BỘ tự động hóa Social Manager.")

    @bot.message_handler(commands=["resume_all"])
    def _resume_all(m: Any) -> None:
        if _guard(m):
            orch.policy.resume_all(actor=str(m.from_user.id))
            bot.reply_to(m, "▶️ Đã bật lại tự động hóa Social Manager.")

    @bot.message_handler(commands=["comments", "unanswered"])
    def _comments(m: Any) -> None:
        if not _guard(m):
            return
        only_un = "unanswered" in (m.text or "")
        rows = orch.store.list_comments(status="unanswered" if only_un else "", limit=10)
        if not rows:
            bot.reply_to(m, "Không có bình luận nào.")
            return
        txt = "\n".join(
            f"#{r['id']} [{r['platform']}/{r['category']}] {html.escape(r['text'][:120])}"
            for r in rows
        )
        bot.reply_to(m, txt[:3900], parse_mode="HTML")

    @bot.message_handler(commands=["reply_queue"])
    def _reply_queue(m: Any) -> None:
        if not _guard(m):
            return
        rows = orch.store.list_reply_queue(status="pending", limit=5)
        if not rows:
            bot.reply_to(m, "Hàng đợi trả lời trống.")
            return
        for r in rows:
            kb = types_mod.InlineKeyboardMarkup()
            kb.row(
                types_mod.InlineKeyboardButton("✅ Duyệt", callback_data=f"{CALLBACK_PREFIX}ar:{r['id']}"),
                types_mod.InlineKeyboardButton("❌ Bỏ", callback_data=f"{CALLBACK_PREFIX}rr:{r['id']}"),
            )
            bot.reply_to(
                m,
                f"💬 <b>Reply #{r['id']}</b> ({html.escape(r['account_id'])}, <i>{html.escape(r['category'])}</i>)\n"
                f"Gốc: {html.escape((r.get('comment_text') or '')[:160])}\n"
                f"Nháp: {html.escape(r['draft_text'][:300])}",
                parse_mode="HTML",
                reply_markup=kb,
            )

    @bot.message_handler(commands=["approve_reply"])
    def _approve_reply(m: Any) -> None:
        if not _guard(m):
            return
        try:
            rid = int(_arg(m))
        except ValueError:
            bot.reply_to(m, "Cú pháp: <code>/approve_reply &lt;id&gt;</code>", parse_mode="HTML")
            return
        res = orch.approve_reply(rid, actor=str(m.from_user.id))
        bot.reply_to(m, html.escape(str(res)), parse_mode="HTML")

    @bot.message_handler(commands=["reject_reply"])
    def _reject_reply(m: Any) -> None:
        if not _guard(m):
            return
        try:
            rid = int(_arg(m))
        except ValueError:
            bot.reply_to(m, "Cú pháp: <code>/reject_reply &lt;id&gt;</code>", parse_mode="HTML")
            return
        res = orch.reject_reply(rid, actor=str(m.from_user.id))
        bot.reply_to(m, html.escape(str(res)), parse_mode="HTML")

    @bot.message_handler(commands=["auto_reply_settings"])
    def _auto_reply_settings(m: Any) -> None:
        if not _guard(m):
            return
        parts = _arg(m).split()
        if len(parts) < 2:
            bot.reply_to(
                m,
                "Cú pháp: <code>/auto_reply_settings &lt;account_id&gt; &lt;DISABLED|SUGGEST_ONLY|APPROVAL_REQUIRED|AUTO_REPLY_APPROVED_CATEGORIES&gt; [cat1,cat2]</code>",
                parse_mode="HTML",
            )
            return
        aid, mode = parts[0], parts[1]
        cats = parts[2].split(",") if len(parts) >= 3 else None
        try:
            pol = orch.policy.set_reply_mode(aid, mode, cats, actor=str(m.from_user.id))
            bot.reply_to(m, f"✅ Đã cập nhật: <code>{html.escape(str(pol))}</code>", parse_mode="HTML")
        except ValueError as exc:
            bot.reply_to(m, f"Lỗi: {exc}")

    @bot.message_handler(commands=["fitness_discovery"])
    def _discovery(m: Any) -> None:
        if not _guard(m):
            return
        query = _arg(m) or "beginner home workout tips"
        found = orch.discovery.discover_youtube(query, limit=5)
        if not found:
            bot.reply_to(m, f"Không tìm thấy bài fitness mới cho từ khóa: {html.escape(query)}")
            return
        lines = [f"🔎 Đã tìm thấy {len(found)} bài fitness mới:"]
        for p in found:
            lines.append(f"#{p['id']} ({p['relevance_score']}/10) {html.escape(p['title'][:80])}\n{p['url']}")
        bot.reply_to(m, "\n".join(lines)[:3900], parse_mode="HTML")

    @bot.message_handler(commands=["engagement_queue"])
    def _eng_queue(m: Any) -> None:
        if not _guard(m):
            return
        rows = orch.store.list_engagement_queue(status="pending", limit=5)
        if not rows:
            bot.reply_to(m, "Hàng đợi tương tác cộng đồng trống.")
            return
        for r in rows:
            kb = types_mod.InlineKeyboardMarkup()
            kb.row(
                types_mod.InlineKeyboardButton("✅ Duyệt", callback_data=f"{CALLBACK_PREFIX}ae:{r['id']}"),
                types_mod.InlineKeyboardButton("❌ Bỏ", callback_data=f"{CALLBACK_PREFIX}re:{r['id']}"),
            )
            bot.reply_to(
                m,
                f"🤝 <b>Engagement #{r['id']}</b> (điểm {r['quality_score']}/10)\n"
                f"Bài: {html.escape(r['target_url'])}\n"
                f"Nháp: {html.escape(r['comment_draft'][:300])}",
                parse_mode="HTML",
                reply_markup=kb,
            )

    @bot.message_handler(commands=["generate_comment"])
    def _gen_comment(m: Any) -> None:
        if not _guard(m):
            return
        parts = _arg(m).split()
        if len(parts) < 2:
            bot.reply_to(m, "Cú pháp: <code>/generate_comment &lt;discovery_post_id&gt; &lt;account_id&gt;</code>", parse_mode="HTML")
            return
        try:
            pid = int(parts[0])
        except ValueError:
            bot.reply_to(m, "Cú pháp: <code>/generate_comment &lt;discovery_post_id (số)&gt; &lt;account_id&gt;</code>", parse_mode="HTML")
            return
        res = orch.engagement.draft_for_post(pid, parts[1])
        bot.reply_to(m, html.escape(str(res)), parse_mode="HTML")

    @bot.message_handler(commands=["approve_comment"])
    def _approve_eng(m: Any) -> None:
        if not _guard(m):
            return
        try:
            eid = int(_arg(m))
        except ValueError:
            bot.reply_to(m, "Cú pháp: <code>/approve_comment &lt;id (số)&gt;</code>", parse_mode="HTML")
            return
        res = orch.engagement.approve(eid, actor=str(m.from_user.id))
        bot.reply_to(m, html.escape(str(res)), parse_mode="HTML")

    @bot.message_handler(commands=["reject_comment"])
    def _reject_eng(m: Any) -> None:
        if not _guard(m):
            return
        try:
            eid = int(_arg(m))
        except ValueError:
            bot.reply_to(m, "Cú pháp: <code>/reject_comment &lt;id (số)&gt;</code>", parse_mode="HTML")
            return
        res = orch.engagement.reject(eid, actor=str(m.from_user.id))
        bot.reply_to(m, html.escape(str(res)), parse_mode="HTML")

    @bot.message_handler(commands=["engagement_status"])
    def _eng_status(m: Any) -> None:
        if not _guard(m):
            return
        p = len(orch.store.list_engagement_queue(status="pending", limit=200))
        a = len(orch.store.list_engagement_queue(status="manual_ready", limit=200))
        r = len(orch.store.list_engagement_queue(status="rejected", limit=200))
        bot.reply_to(m, f"🤝 Engagement: chờ duyệt={p}, đã duyệt (sẵn sàng đăng tay)={a}, bỏ={r}")

    if include_analytics_legacy:
        @bot.message_handler(commands=["analytics", "growth_report"])
        def _growth(m: Any) -> None:
            if _guard(m):
                bot.reply_to(m, html.escape(orch.growth.growth_report_text())[:3900], parse_mode="HTML")
    else:
        @bot.message_handler(commands=["growth_report"])
        def _growth_only(m: Any) -> None:
            if _guard(m):
                bot.reply_to(m, html.escape(orch.growth.growth_report_text())[:3900], parse_mode="HTML")

    @bot.message_handler(commands=["top_content"])
    def _top(m: Any) -> None:
        if not _guard(m):
            return
        items = orch.growth.top_content(limit=5)
        if not items:
            bot.reply_to(m, "Chưa có bài đo được.")
            return
        txt = "\n".join(f"• [{x['platform']}] {x['views']} views — {html.escape(x['title'])}" for x in items)
        bot.reply_to(m, txt[:3900], parse_mode="HTML")

    @bot.message_handler(commands=["content_insights"])
    def _insights(m: Any) -> None:
        if _guard(m):
            txt = "\n".join(f"• {r}" for r in orch.growth.generate_recommendations())
            bot.reply_to(m, html.escape(txt)[:3900], parse_mode="HTML")

    @bot.message_handler(commands=["audience_insights"])
    def _audience(m: Any) -> None:
        if _guard(m):
            bot.reply_to(m, html.escape(orch.audience.insights_text())[:3900], parse_mode="HTML")

    if include_analytics_legacy:
        @bot.message_handler(commands=["daily_report"])
        def _daily(m: Any) -> None:
            if _guard(m):
                bot.reply_to(m, html.escape(orch.daily_report_text())[:3900], parse_mode="HTML")

    @bot.callback_query_handler(func=lambda c: bool((c.data or "").startswith(CALLBACK_PREFIX)))
    def _sm_callback(c: Any) -> None:
        if not is_admin_fn(c.from_user):
            bot.answer_callback_query(c.id, "Chỉ admin mới duyệt được.")
            return
        action, _, raw_id = c.data[len(CALLBACK_PREFIX):].partition(":")
        try:
            item_id = int(raw_id)
        except ValueError:
            bot.answer_callback_query(c.id, "ID không hợp lệ.")
            return
        if action == "ar":
            res = orch.approve_reply(item_id, actor=str(c.from_user.id))
        elif action == "rr":
            res = orch.reject_reply(item_id, actor=str(c.from_user.id))
        elif action == "ae":
            res = orch.engagement.approve(item_id, actor=str(c.from_user.id))
        elif action == "re":
            res = orch.engagement.reject(item_id, actor=str(c.from_user.id))
        else:
            res = {"ok": False}
        bot.answer_callback_query(c.id, f"Xong: {res.get('status', res.get('ok'))}")
