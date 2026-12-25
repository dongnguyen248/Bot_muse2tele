# Phase 2.1 — Universal Publishing Policy Guard Architecture

## Shared Component: `social_manager/publishing_guard.py`
- `PublishingPolicyGuard.validate(content_category, content_metadata, destination, channel_topic_mapping)`
- Returns structured `{allowed, status, reason_code, detail, resolved_category, checked_destinations}`.
- **Fail-closed rules:**
  - Missing topic/category → `BLOCKED` (`missing_topic`) — **never** inferred from profile name alone.
  - Missing `channel_topic_mapping` → `BLOCKED` (`policy_unavailable`).
  - Missing destination → `BLOCKED` (`missing_destination`).
  - Unknown destination in `channel_topics` → `BLOCKED` (`unknown_channel_mapping`).
  - Cross-topic mismatch (e.g. `life-philosophy` → `daily-home-fit`) → `BLOCKED` (`topic_route_mismatch`).
- Explicit alias normalization only: `fitness` ↔ `daily-home-fit`. `life-philosophy` never matches `daily-home-fit`.
- Read-only `load_channel_topics(post_map_path)` never mutates `post_map.json` or `A1`.
