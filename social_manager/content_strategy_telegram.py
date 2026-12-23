# -*- coding: utf-8 -*-
"""
Telegram administrative monitoring & controls for PR 2 Content Strategy Automation.
Reuses the existing Muse2Tele TeleBot and `is_admin_fn` authorization (no second bot).
Not auto-registered on import — must be explicitly wired when PR 2 activation is approved.
"""

from __future__ import annotations

import html
from typing import Any, Callable

from .content_strategy import ContentStrategyScheduler

STRATEGY_COMMANDS = [
    ("strategy_today", "Xem job video hôm nay (chủ đề, trạng thái tạo/QA/đăng)"),
    ("strategy_history", "Xem lịch sử các job video gần đây"),
    ("strategy_retry", "Thử lại job tạo video đã fail hẳn (/strategy_retry <id>)"),
    ("strategy_resolve", "Xử lý job uncertain (/strategy_resolve <id> <completed|failed|retry>)"),
    ("strategy_disable", "Tạm tắt tự động hóa lịch nội dung luân phiên"),
    ("strategy_enable", "Bật lại tự động hóa lịch nội dung luân phiên"),
]


def format_job_summary(job: dict[str, Any]) -> str:
    plat = job.get("platform_results") or {}
    links = [f"{p}: {v.get('url') or v.get('status')}" for p, v in plat.items()]
    links_txt = "\n  • ".join(links) if links else "(chưa đăng)"
    return (
        f"📅 <b>{html.escape(str(job.get('day')))}</b> | <b>{html.escape(str(job.get('category')))}</b> (#{job.get('id')})\n"
        f"• Chủ đề: {html.escape(str(job.get('theme') or '')[:120])}\n"
        f"• Tạo video: <code>{job.get('status')}</code> (lần thử {job.get('attempts')}/{job.get('max_attempts')})\n"
        f"• QA: <code>{job.get('qa_status')}</code> {html.escape(str(job.get('qa_notes') or ''))}\n"
        f"• Đăng bài: <code>{job.get('publish_status')}</code> (lần thử {job.get('publish_attempts')})\n"
        f"• Kênh:\n  • {html.escape(links_txt)}"
        + (f"\n• Lỗi: {html.escape(str(job.get('last_error'))[:200])}" if job.get("last_error") else "")
    )


def register_strategy_handlers(
    bot: Any,
    sched: ContentStrategyScheduler,
    profile_name: str,
    is_admin_fn: Callable[[Any], bool],
) -> None:
    def _guard(m: Any) -> bool:
        if not is_admin_fn(m.from_user):
            bot.reply_to(m, "Chỉ admin mới dùng được lệnh quản trị Content Strategy.")
            return False
        return True

    def _arg(m: Any) -> str:
        return (m.text or "").partition(" ")[2].strip()

    @bot.message_handler(commands=["strategy_today"])
    def _today(m: Any) -> None:
        if not _guard(m):
            return
        job = sched.get_today_job(profile_name)
        if not job:
            bot.reply_to(m, "Hôm nay chưa có job nội dung luân phiên nào.")
            return
        bot.reply_to(m, format_job_summary(job), parse_mode="HTML")

    @bot.message_handler(commands=["strategy_history"])
    def _history(m: Any) -> None:
        if not _guard(m):
            return
        jobs = sched.list_jobs(limit=7)
        if not jobs:
            bot.reply_to(m, "Chưa có lịch sử job nội dung nào.")
            return
        lines = [
            f"#{j['id']} {j['day']} [{j['category']}] gen={j['status']} qa={j['qa_status']} pub={j['publish_status']}"
            for j in jobs
        ]
        bot.reply_to(m, html.escape("\n".join(lines)), parse_mode="HTML")

    @bot.message_handler(commands=["strategy_retry"])
    def _retry(m: Any) -> None:
        if not _guard(m):
            return
        try:
            jid = int(_arg(m))
        except ValueError:
            bot.reply_to(m, "Cú pháp: <code>/strategy_retry &lt;job_id&gt;</code>", parse_mode="HTML")
            return
        res = sched.retry_failed_generation(jid)
        if not res:
            bot.reply_to(m, "Chỉ thử lại được job đang ở trạng thái <code>failed</code>.", parse_mode="HTML")
            return
        bot.reply_to(m, f"✅ Đã đưa job #{jid} về trạng thái <code>pending</code>.", parse_mode="HTML")

    @bot.message_handler(commands=["strategy_resolve"])
    def _resolve(m: Any) -> None:
        if not _guard(m):
            return
        parts = _arg(m).split()
        if len(parts) < 2 or parts[1] not in ("completed", "failed", "retry"):
            bot.reply_to(m, "Cú pháp: <code>/strategy_resolve &lt;job_id&gt; &lt;completed|failed|retry&gt;</code>", parse_mode="HTML")
            return
        try:
            jid = int(parts[0])
        except ValueError:
            bot.reply_to(m, "job_id phải là số nguyên.")
            return
        res = sched.resolve_uncertain(jid, parts[1])
        if not res:
            bot.reply_to(m, f"Không tìm thấy job #{jid}.")
            return
        bot.reply_to(m, f"✅ Job #{jid} đã chuyển sang <code>{res['status']}</code>.", parse_mode="HTML")

    @bot.message_handler(commands=["strategy_disable"])
    def _disable(m: Any) -> None:
        if not _guard(m):
            return
        sched.set_enabled(False)
        bot.reply_to(m, "⏸ Đã TẮT tự động hóa lịch nội dung luân phiên.")

    @bot.message_handler(commands=["strategy_enable"])
    def _enable(m: Any) -> None:
        if not _guard(m):
            return
        sched.set_enabled(True)
        bot.reply_to(m, "▶️ Đã BẬT tự động hóa lịch nội dung luân phiên.")
