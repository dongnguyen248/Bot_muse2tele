# -*- coding: utf-8 -*-
"""Stage D.21 deterministic tests — Scheduled read-only Muse quota reassessment."""

from __future__ import annotations

import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

from social_manager.quota_recovery import (
    DEFAULT_REASSESS_INTERVAL_SECONDS,
    MuseQuotaRecoveryMonitor,
    classify_quota_ui,
    inspect_running_profile_quota,
)


class _FakeBrowser:
    def __init__(self, *, running: bool, tabs=None, dom=None, raise_err=None):
        self._running = running
        self._tabs = tabs or [{"index": 0, "url": "https://muse.ai/", "active": True}]
        self._dom = dom or {}
        self._raise_err = raise_err
        self.tab = None
        self.launch_called = False
        self.eval_calls = 0
        self.eval_timeouts = []

    def is_running(self):
        return self._running

    def launch(self, *_a, **_kw):
        self.launch_called = True
        raise AssertionError("Must NEVER auto-launch a stopped browser profile!")

    def tabs(self):
        if self._raise_err:
            raise self._raise_err
        return self._tabs

    def evaluate(self, _js, timeout=90):
        self.eval_calls += 1
        self.eval_timeouts.append(timeout)
        if self._raise_err:
            raise self._raise_err
        return self._dom


def test_inspect_running_profile_never_launches_stopped_browser():
    stopped = _FakeBrowser(running=False)
    snap = inspect_running_profile_quota("dacdong.na", browser_factory=lambda _p: stopped)
    assert stopped.launch_called is False
    assert stopped.eval_calls == 0
    assert snap["browser_running"] is False
    st, _, err = classify_quota_ui(snap)
    assert st == "SESSION_ERROR" and err == "muse_session_requires_login"


def test_inspect_running_profile_classifies_exhausted_positive_unverified_and_errors():
    # 1. Explicit exhaustion
    fb_ex = _FakeBrowser(
        running=True,
        dom={
            "url": "https://muse.ai/",
            "logged_in": True,
            "exhausted_banner": "You’ve reached your weekly video generation limit. Upgrade now to create more videos.",
            "positive_quota_evidence": "",
            "banner_checked": True,
        },
    )
    st, ev, _ = classify_quota_ui(inspect_running_profile_quota("Lieu Nhu Yen", browser_factory=lambda _p: fb_ex))
    assert st == "EXHAUSTED" and "weekly video generation limit" in ev

    # 2. Explicit positive evidence
    fb_pos = _FakeBrowser(
        running=True,
        dom={
            "url": "https://muse.ai/",
            "logged_in": True,
            "exhausted_banner": "",
            "positive_quota_evidence": "Video generations remaining: 7",
            "banner_checked": True,
        },
    )
    st2, ev2, _ = classify_quota_ui(inspect_running_profile_quota("Lieu Nhu Yen", browser_factory=lambda _p: fb_pos))
    assert st2 == "RECOVERY_CONFIRMED" and "remaining: 7" in ev2

    # 3. Banner absent without positive evidence -> AVAILABLE_UNVERIFIED
    fb_unv = _FakeBrowser(
        running=True,
        dom={
            "url": "https://muse.ai/",
            "logged_in": True,
            "exhausted_banner": "",
            "positive_quota_evidence": "",
            "banner_checked": True,
        },
    )
    st3, _, _ = classify_quota_ui(inspect_running_profile_quota("Lieu Nhu Yen", browser_factory=lambda _p: fb_unv))
    assert st3 == "AVAILABLE_UNVERIFIED"

    # 4. Logged out session
    fb_out = _FakeBrowser(
        running=True,
        dom={"url": "https://muse.ai/login", "logged_in": False, "banner_checked": True},
    )
    st4, _, _ = classify_quota_ui(inspect_running_profile_quota("Lieu Nhu Yen", browser_factory=lambda _p: fb_out))
    assert st4 == "SESSION_ERROR"

    # 5. Browser inspection failure -> CHECK_ERROR
    fb_err = _FakeBrowser(running=True, raise_err=RuntimeError("cdp_timeout"))
    st5, _, err5 = classify_quota_ui(inspect_running_profile_quota("Lieu Nhu Yen", browser_factory=lambda _p: fb_err))
    assert st5 == "CHECK_ERROR" and "cdp_timeout" in err5

    # 6. Missing quota info -> UNKNOWN
    st6, _, _ = classify_quota_ui({"url": "https://muse.ai/", "logged_in": True, "banner_checked": False})
    assert st6 == "UNKNOWN"


def test_reassess_profiles_24h_idempotency_and_notification_dedup(tmp_path: Path):
    db = tmp_path / "d21.db"
    sent = []
    mon = MuseQuotaRecoveryMonitor(db_path=db, notify_fn=lambda m: (sent.append(m), True)[1])
    assert DEFAULT_REASSESS_INTERVAL_SECONDS == 86400.0

    calls = {"Lieu Nhu Yen": 0, "dacdong.na": 0}
    state_map = {
        "Lieu Nhu Yen": {
            "url": "https://muse.ai/",
            "logged_in": True,
            "banner_checked": True,
            "exhausted_banner": "You’ve reached your weekly video generation limit.",
        },
        "dacdong.na": {"browser_running": False, "logged_in": False, "url": ""},
    }

    def snap(prof: str):
        calls[prof] += 1
        return state_map[prof]

    now = datetime(2026, 12, 24, 9, 0, tzinfo=timezone.utc)
    r1 = mon.reassess_profiles(["Lieu Nhu Yen", "dacdong.na"], snap, now=now)
    assert [x["status"] for x in r1] == ["EXHAUSTED", "SESSION_ERROR"]
    assert calls == {"Lieu Nhu Yen": 1, "dacdong.na": 1}
    assert len(sent) == 2

    # Second run immediately (using same wall-clock interval -> skipped as not_due!)
    r2 = mon.reassess_profiles(["Lieu Nhu Yen", "dacdong.na"], snap, now=datetime.now(timezone.utc))
    assert all(x["skipped"] is True and x["reason"] == "not_due" for x in r2)
    assert calls == {"Lieu Nhu Yen": 1, "dacdong.na": 1}
    assert len(sent) == 2

    # Force re-check with unchanged state -> NO duplicate notification
    r3 = mon.reassess_profiles(["Lieu Nhu Yen", "dacdong.na"], snap, force=True)
    assert all(x["notified"] is False for x in r3)
    assert len(sent) == 2

    # 25 hours later with positive recovery evidence -> RECOVERY_CONFIRMED + 1 notification
    state_map["Lieu Nhu Yen"] = {
        "url": "https://muse.ai/",
        "logged_in": True,
        "banner_checked": True,
        "exhausted_banner": "",
        "positive_quota_evidence": "Video generations remaining: 5",
    }
    later = datetime.now(timezone.utc) + timedelta(hours=25)
    r4 = mon.reassess_profiles(["Lieu Nhu Yen"], snap, now=later)
    assert r4[0]["status"] == "RECOVERY_CONFIRMED" and r4[0]["notified"] is True
    assert len(sent) == 3


def test_reassess_profiles_blocks_overlapping_concurrent_check(tmp_path: Path):
    db = tmp_path / "d21_conc.db"
    mon = MuseQuotaRecoveryMonitor(db_path=db)
    entered = threading.Event()
    release = threading.Event()

    def slow(_prof: str):
        entered.set()
        release.wait(timeout=5)
        return {"url": "https://muse.ai/", "logged_in": True, "banner_checked": True}

    t = threading.Thread(target=lambda: mon.reassess_profiles(["Lieu Nhu Yen"], slow, force=True))
    t.start()
    entered.wait(timeout=5)
    r2 = mon.reassess_profiles(["Lieu Nhu Yen"], lambda _p: {"url": "https://muse.ai/"}, force=True)
    release.set()
    t.join()
    assert r2[0]["status"] == "skipped_concurrent" and r2[0]["skipped"] is True


def test_foxprofile_evaluate_timeout_default_and_scoped_quota_timeout():
    import sys
    from types import SimpleNamespace

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "foxprofile"))
    from foxprofile_client import FoxProfileBrowser

    seen_timeouts = []

    class _FakeSession:
        def __init__(self):
            self.headers = {}

        def request(self, _method, _url, timeout=None, **_kw):
            seen_timeouts.append(timeout)
            return SimpleNamespace(ok=True, status_code=200, json=lambda: {"result": {"ok": True}})

    fb = FoxProfileBrowser("Lieu Nhu Yen")
    fb._http = _FakeSession()

    # Default remains 90s for existing callers
    fb.evaluate("() => 1")
    assert seen_timeouts[-1] == 90

    # Explicit timeout=20 propagates directly to requests.Session.request()
    fb.evaluate("() => 1", timeout=20)
    assert seen_timeouts[-1] == 20

    # Quota inspection passes timeout=20 explicitly and never launches browser
    fake_run = _FakeBrowser(
        running=True,
        dom={"url": "https://muse.ai/", "logged_in": True, "banner_checked": True},
    )
    snap_ok = inspect_running_profile_quota("Lieu Nhu Yen", browser_factory=lambda _p: fake_run)
    assert fake_run.eval_timeouts == [20]
    assert fake_run.launch_called is False
    assert snap_ok["inspected_at"]

    # Timeout error becomes CHECK_ERROR (never EXHAUSTED / RECOVERY_CONFIRMED)
    fake_to = _FakeBrowser(running=True, raise_err=TimeoutError("read timed out"))
    snap_to = inspect_running_profile_quota("Lieu Nhu Yen", browser_factory=lambda _p: fake_to)
    assert snap_to["inspected_at"]
    st, _, err = classify_quota_ui(snap_to)
    assert st == "CHECK_ERROR" and "read timed out" in err
