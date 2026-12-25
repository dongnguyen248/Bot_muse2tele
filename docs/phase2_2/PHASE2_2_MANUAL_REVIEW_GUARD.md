# Phase 2.2 — Manual Telegram Review Card Guard

## File Modified
- `muse_telebot/muse_telebot.py` (`review_card_decide`, lines ~8726–8777)

## Behavior
1. Triggers only for approving actions (`action in ("go", "gt")`). Reject/redo actions (`rk`, `rv`, `ra`) remain unaffected.
2. Reads the pending review item (`status == "cho_duyet"`), resolves its video path, profile, and `topic` from `.kit.json`.
3. Loads `channel_topics` read-only via `load_channel_topics()` and route destination via `post_routes.load_map().get("routes")`.
4. Calls `PublishingPolicyGuard.validate(content_category=_topic, destination=_dest, channel_topic_mapping=_ch_topics)` **before** `take(state)` mutates status or deletes `.review.json`.
5. Logs every decision (allowed or blocked) using `audit_policy_decision(..., source="manual_review_card", correlation_id=str(rid), external_action_attempted=False)`.
6. On block or unexpected guard exception:
   - Returns immediately without mutating `post_reviews` or removing `.review.json`.
   - Answers callback query with `BLOCKED: <reason_code>`.
   - Replies to the Telegram card explaining the block and that the file is preserved for owner inspection.
