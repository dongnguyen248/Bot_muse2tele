# -*- coding: utf-8 -*-
"""
AI Growth Optimization & Audience Intelligence Agents.
Reuses real analytics persisted by social_post/stats.py (data/stats/*.jsonl)
and social_post/data/posted_history.json. Never fabricates metrics!
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from .storage import SocialStore

ROOT_DIR = Path(__file__).resolve().parent.parent
SOCIAL_DATA = ROOT_DIR / "social_post" / "data"


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    out.append(obj)
            except ValueError:
                continue
    except OSError:
        pass
    return out


class GrowthOptimizerAgent:
    """Analyzes real saved analytics and produces actionable content recommendations."""

    def __init__(self, data_dir: Path | str | None = None) -> None:
        self.data_dir = Path(data_dir) if data_dir else SOCIAL_DATA

    def collect_latest_metrics(self) -> list[dict[str, Any]]:
        stats_dir = self.data_dir / "stats"
        if not stats_dir.is_dir():
            return []
        rows: list[dict[str, Any]] = []
        for jf in sorted(stats_dir.glob("*.jsonl")):
            snaps = _read_jsonl(jf)
            if not snaps:
                continue
            latest = snaps[-1]
            profile = latest.get("profile") or jf.stem
            for plat in latest.get("platforms") or []:
                posts = plat.get("posts") or []
                total_views = sum(int(p.get("views") or 0) for p in posts)
                total_likes = sum(int(p.get("likes") or 0) for p in posts)
                total_comments = sum(int(p.get("comments") or 0) for p in posts)
                total_shares = sum(int(p.get("shares") or 0) for p in posts)
                eng_rate = (
                    round((total_likes + total_comments + total_shares) / total_views * 100.0, 2)
                    if total_views > 0 else 0.0
                )
                rows.append({
                    "profile": profile,
                    "platform": plat.get("platform") or "",
                    "account": plat.get("name") or plat.get("account") or "",
                    "followers": plat.get("followers"),
                    "posts_measured": len(posts),
                    "total_views": total_views,
                    "total_likes": total_likes,
                    "total_comments": total_comments,
                    "total_shares": total_shares,
                    "engagement_rate_pct": eng_rate,
                    "snapshot_at": latest.get("at") or "",
                    "posts": posts,
                })
        return rows

    def top_content(self, limit: int = 5) -> list[dict[str, Any]]:
        all_posts: list[dict[str, Any]] = []
        for row in self.collect_latest_metrics():
            for p in row["posts"]:
                views = int(p.get("views") or 0)
                likes = int(p.get("likes") or 0)
                comments = int(p.get("comments") or 0)
                all_posts.append({
                    "profile": row["profile"],
                    "platform": row["platform"],
                    "title": str(p.get("title") or "")[:80],
                    "views": views,
                    "likes": likes,
                    "comments": comments,
                    "at": p.get("at") or "",
                })
        all_posts.sort(key=lambda x: (x["views"], x["likes"] + x["comments"]), reverse=True)
        return all_posts[:limit]

    def generate_recommendations(self) -> list[str]:
        metrics = self.collect_latest_metrics()
        if not metrics:
            return ["Chưa có dữ liệu analytics trong data/stats/*.jsonl — chạy stats.py để thu thập số liệu thật trước khi tối ưu."]
        recs: list[str] = []
        best = max(metrics, key=lambda m: m["total_views"])
        if best["total_views"] > 0:
            recs.append(
                f"Nền tảng đang có lượt xem cao nhất: {best['platform']} ({best['account']}) với {best['total_views']} lượt xem, "
                f"tỷ lệ tương tác {best['engagement_rate_pct']}%."
            )
        zero_plat = [m for m in metrics if m["posts_measured"] == 0]
        if zero_plat:
            names = ", ".join(f"{m['platform']}({m['account']})" for m in zero_plat)
            recs.append(f"Các kênh chưa có bài được đo: {names} — tiếp tục đăng đều trong khung giờ random để thu thập baseline.")
        recs.append("Ưu tiên format beginner home workout ngắn (20–40s) với hook 0–3 giây rõ ràng và giữ nguyên nhân vật cố định.")
        return recs

    def growth_report_text(self) -> str:
        metrics = self.collect_latest_metrics()
        if not metrics:
            return "📈 Growth Report: chưa có số liệu đo (data/stats/*.jsonl trống)."
        lines = ["📈 Growth Report (từ dữ liệu stats.py thật):"]
        for m in metrics:
            lines.append(
                f"- {m['platform']} | {m['account']}: followers={m['followers']}, "
                f"posts={m['posts_measured']}, views={m['total_views']}, eng={m['engagement_rate_pct']}%"
            )
        lines.append("\nKhuyến nghị:")
        for r in self.generate_recommendations():
            lines.append(f"• {r}")
        return "\n".join(lines)


class AudienceIntelligenceAgent:
    """Builds persistent audience interest summaries, sentiment breakdown, and FAQs."""

    def __init__(self, store: SocialStore) -> None:
        self.store = store

    def update_from_comment(self, comment_text: str, category: str) -> None:
        if category in ("fitness_question", "workout_routine_request", "exercise_technique_question", "info_request", "general_question"):
            pat = " ".join((comment_text or "").lower().split())[:100]
            self.store.record_faq(category, pat, comment_text)

    def summary(self) -> dict[str, Any]:
        comments = self.store.list_comments(limit=200)
        cat_counts = Counter(c["category"] for c in comments)
        sent_counts = Counter(c["sentiment"] for c in comments)
        faqs = self.store.top_faqs(limit=5)
        return {
            "total_comments": len(comments),
            "by_category": dict(cat_counts.most_common()),
            "by_sentiment": dict(sent_counts),
            "top_faqs": faqs,
        }

    def insights_text(self) -> str:
        s = self.summary()
        if s["total_comments"] == 0:
            return "🧠 Audience Insights: chưa có bình luận nào được ghi nhận."
        lines = [
            f"🧠 Audience Insights ({s['total_comments']} bình luận):",
            f"- Sắc thái: {s['by_sentiment']}",
            f"- Nhóm chủ đề: {s['by_category']}",
        ]
        if s["top_faqs"]:
            lines.append("- Câu hỏi lặp lại nhiều:")
            for f in s["top_faqs"]:
                lines.append(f"  • ({f['count']}x) {f['sample_comment'][:80]}")
        return "\n".join(lines)
