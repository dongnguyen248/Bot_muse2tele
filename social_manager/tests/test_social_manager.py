# -*- coding: utf-8 -*-
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from social_manager import SocialOrchestrator
from social_manager.community import score_post_relevance


def test_reply_classification_and_bilingual_kb(tmp_path):
    orch = SocialOrchestrator(db_path=tmp_path / "sm.db", social_data_dir=tmp_path)

    # Plank belly fat example (EN)
    r_en = orch.reply_engine.generate_reply("Can I lose belly fat by doing plank every day?")
    assert r_en["category"] == "fitness_question"
    assert r_en["language"] == "en"
    assert "core strength" in r_en["reply_text"] and "doesn't specifically burn belly fat" in r_en["reply_text"]

    # Vietnamese fitness question
    r_vi = orch.reply_engine.generate_reply("Tập plank mỗi ngày có giảm mỡ bụng không?")
    assert r_vi["category"] == "fitness_question"
    assert r_vi["language"] == "vi"
    assert "cơ lõi" in r_vi["reply_text"]

    # Escalated categories MUST never auto-reply
    assert orch.reply_engine.classify("My lower back hurts when doing squats")["escalated"] is True
    assert orch.reply_engine.classify("Buy followers cheap click link")["category"] == "spam"
    assert orch.reply_engine.classify("Invest in crypto earn $500/day")["category"] == "scam"
    assert orch.reply_engine.classify("Magic pill guaranteed lose 10kg in 3 days")["category"] == "dangerous_misinformation"
    assert orch.reply_engine.classify("This workout plan is terrible, I want a refund")["category"] == "complaint"


def test_account_care_policy_pause_and_dedup(tmp_path):
    orch = SocialOrchestrator(db_path=tmp_path / "sm.db", social_data_dir=tmp_path)
    acc = "fanpage:1449298061607830"
    orch.policy.set_reply_mode(acc, "AUTO_REPLY_APPROVED_CATEGORIES", ["positive_feedback", "medical_or_injury"])
    # Escalated category must be stripped from approved_categories
    pol = orch.policy.get_account_policy(acc)
    assert "medical_or_injury" not in pol["approved_categories"]

    # Low-risk comment -> drafted; without FB token honestly stays manual_ready (never fakes published!)
    res1 = orch.ingest_comment(acc, "fanpage", "Love this workout! 💪", external_comment_id="c1")
    assert res1["ok"] and res1["published"] is False and res1["note"].startswith("manual_required")

    # Duplicate external_comment_id ignored
    res_dup = orch.ingest_comment(acc, "fanpage", "Love this workout! 💪", external_comment_id="c1")
    assert res_dup["duplicate"] is True

    # Global pause blocks auto-reply
    orch.policy.pause_all()
    assert orch.policy.should_auto_reply(acc, "positive_feedback") == (False, "global_paused")
    orch.policy.resume_all()


def test_community_discovery_engagement_and_approval(tmp_path):
    orch = SocialOrchestrator(db_path=tmp_path / "sm.db", social_data_dir=tmp_path)
    topic, rel, val = score_post_relevance("Simple beginner workout routine at home?")
    assert topic and rel >= 5.5 and val >= 8.0
    assert score_post_relevance("Best crypto coin to buy now?")[1] == 0.0

    saved = orch.discovery.ingest_posts([
        {"platform": "youtube", "url": "https://yt/1", "title": "Simple beginner workout routine at home?"},
        {"platform": "youtube", "url": "https://yt/2", "title": "Best crypto trading signal"},
    ])
    assert len(saved) == 1
    draft = orch.engagement.draft_for_post(saved[0]["id"], "fanpage:111")
    assert draft["ok"] and draft["quality_score"] >= 8.0

    # Duplicate target blocked
    assert orch.engagement.draft_for_post(saved[0]["id"], "fanpage:111")["ok"] is False

    # Approval transitions to manual_ready (never bypasses third-party rules)
    app = orch.engagement.approve(draft["id"])
    assert app["ok"] and app["status"] == "manual_ready"


def test_growth_reuses_real_stats_and_tasks_persist(tmp_path):
    stats_dir = tmp_path / "stats"
    stats_dir.mkdir()
    snap = {
        "at": "2026-12-20T08:00",
        "profile": "Lieu Nhu Yen",
        "platforms": [
            {
                "platform": "youtube",
                "account": "Fitnesstrainer-u9o",
                "followers": 5,
                "posts": [{"title": "Squats Workout", "views": 120, "likes": 10, "comments": 2, "shares": 1}],
            }
        ],
    }
    (stats_dir / "Lieu_Nhu_Yen.jsonl").write_text(json.dumps(snap) + "\n", encoding="utf-8")
    (tmp_path / "post_map.json").write_text(
        json.dumps({"profiles": {"Lieu Nhu Yen": {"fanpages": [{"id": "1449298061607830", "name": "Daily Home Fit"}], "youtube": "Fitnesstrainer-u9o"}}}),
        encoding="utf-8",
    )

    orch = SocialOrchestrator(db_path=tmp_path / "sm.db", social_data_dir=tmp_path)
    assert len(orch.registry.list_accounts()) == 2
    top = orch.growth.top_content(limit=3)
    assert top[0]["views"] == 120
    assert "youtube" in orch.growth.growth_report_text()

    # Persistent task survives reopening DB
    tid, created = orch.store.enqueue_task("daily:2026-12-20", "daily_report")
    assert created is True
    orch2 = SocialOrchestrator(db_path=tmp_path / "sm.db", social_data_dir=tmp_path)
    assert orch2.run_due_tasks() == 1
    assert orch2.store.get_setting("last_daily_report")
