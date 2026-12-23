# -*- coding: utf-8 -*-
"""
Muse2Tele Upgrade: AI Social Media Growth & Autonomous Account Care Platform.

Reuses existing Muse2Tele infrastructure (post_map.json, fb_personal.json, fb_cooldown.json,
data/stats/*.jsonl, data/posted_history.json, Telegram Bot, FoxProfile, Muse) without duplicating
video generation, daily publishing, or account registries.
"""

from .storage import SocialStore
from .policy_engine import (
    AUTO_REPLY_MODES,
    COMMENT_CATEGORIES,
    PLATFORM_CAPABILITIES,
    PolicyEngine,
)
from .account_registry import AccountRegistry
from .reply_engine import ReplyEngine
from .community import CommunityDiscoveryAgent, CommunityEngagementAgent
from .growth import GrowthOptimizerAgent, AudienceIntelligenceAgent
from .orchestrator import SocialOrchestrator

__all__ = [
    "SocialStore",
    "PolicyEngine",
    "AccountRegistry",
    "ReplyEngine",
    "CommunityDiscoveryAgent",
    "CommunityEngagementAgent",
    "GrowthOptimizerAgent",
    "AudienceIntelligenceAgent",
    "SocialOrchestrator",
    "AUTO_REPLY_MODES",
    "COMMENT_CATEGORIES",
    "PLATFORM_CAPABILITIES",
]
