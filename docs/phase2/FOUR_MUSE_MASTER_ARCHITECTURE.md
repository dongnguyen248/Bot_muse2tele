# Four Muse Workers — One Master Strategy — One Video Per Day

## 1. Architecture Overview
Reuses `UnifiedChannelManager`, `StageDOrchestratorLoop`, `social_manager.db` (SQLite WAL), `MuseDispatchAdapter`, `video_qa.py`, `FoxProfilePublishingCallback`, and `watchdog.py`. Zero new brokers, zero second Telegram bot.

```mermaid
flowchart TB
    Owner["Owner (Explicit Strategy Config)"] --> Cfg["content_strategy.json<br/>(Canonical Lieu Nhu Yen Master)"]
    Cfg --> UM["UnifiedChannelManager<br/>(self.strategy + self.master)"]
    UM --> Camp[("master_daily_campaigns<br/>UNIQUE business_date<br/>key=master:daily:YYYY-MM-DD")]
    UM --> Reg[("muse_worker_registry<br/>4 execution workers")]
    UM --> Rot[("master_rotation_state<br/>persistent round-robin")]

    subgraph Pool["4 Interchangeable Muse Workers"]
        W1["worker-1: Lieu Nhu Yen"]
        W2["worker-2: dacdong.na"]
        W3["worker-3: dacdong.hcm"]
        W4["worker-4: dtaolaixe"]
    end

    Camp -->|"Canonical prompt + char ID"| Pool
    Pool -->|"Single asset + SHA256"| QA["video_qa.py (fail-closed)"]
    QA --> RG["validate_publishing_route()<br/>(blocks life-philosophy -> daily-home-fit)"]
    RG --> Pub["FoxProfilePublishingCallback<br/>(same asset -> FB / TikTok / YT)"]
```

## 2. Global One-Video-Per-Day Invariant
- Uniqueness key: **`master:daily:<YYYY-MM-DD>`** (`Asia/Ho_Chi_Minh`).
- `business_date` has a SQLite **`UNIQUE`** constraint in `master_daily_campaigns`.
- Worker identity (`selected_worker_id`) is an **attribute**, never part of the uniqueness key.
- Atomic `BEGIN IMMEDIATE` transaction prevents duplicates across concurrent ticks, restarts, and callbacks.

## 3. Persistent Round-Robin Selection
1. Load all workers ordered by `worker_id`.
2. Start immediately after `master_rotation_state.last_worker_id` (wrap around).
3. Derive explicit state: `AVAILABLE`, `EXHAUSTED`, `UNKNOWN`, `OFFLINE`, `DISABLED`, `BUSY`, `ERROR`.
4. **ONLY positively verified `AVAILABLE`** workers may be selected. `UNKNOWN != AVAILABLE`.
5. Record every skipped worker and exact reason in `skipped_workers_json`.
6. Atomically reserve lease (`lease_campaign_id`, `health_state='BUSY'`) and advance `master_rotation_state`.
7. If zero workers are eligible, persist campaign as `BLOCKED` (`no_eligible_worker`) — never create 4 fallback jobs or call Muse.

## 4. Failure & Recovery Behavior
- `GENERATING` / `PUBLISHING` interrupted by restart → transitions safely to **`UNCERTAIN`** (never blindly regenerates or republishes).
- `quota_exhausted` → releases lease, marks worker `EXHAUSTED`, marks campaign `FAILED` (no retry on same exhausted worker).
- QA failure → `QA_REJECTED` (blocks publishing).
- Route mismatch → `BLOCKED` (blocks publishing).
- Same approved asset published once per `(campaign_id, platform, destination)` — zero regeneration per platform.
