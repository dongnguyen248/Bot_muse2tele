import atexit
import contextlib
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from typing import Any

from ...core.config import (
    AUTO_RELAUNCH_ON_CRASH,
    DATA_DIR,
    LAUNCH_BACKOFF,
    LAUNCH_FAILURE_LIMIT,
    LAUNCH_FAILURE_WINDOW,
)
from ...core.logging import get_logger
from ...core.strings import get_string
from ...models.profile import Profile
from . import orphans
from .control import TOKEN_HEADER
from .process import spawn_browser, terminate, wait_for_exit

logger = get_logger("browser.launcher")

_NOISY_PREFIXES = (
    "- [pid=",
    "console.error:",
    "Crash Annotation",
    "JavaScript error:",
    "WARNING: At least one completion condition",
)


class _LaunchResult:
    """Outcome of one launch, settled once the browser is ready or has failed."""

    def __init__(self) -> None:
        self.settled = threading.Event()
        self.ok = False
        self.error: str | None = None
        self._lock = threading.Lock()

    def settle(self, ok: bool, error: str | None = None) -> None:
        with self._lock:
            if self.settled.is_set():
                return
            self.ok = ok
            self.error = error
            self.settled.set()


class ProfileBusyError(Exception):
    """The profile's browser is running or another operation holds its data dir."""


class BrowserControlError(Exception):
    """A page action failed or the profile has no controllable browser."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class BrowserLauncher:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_sessions: dict[str, subprocess.Popen] = {}
        self._stop_notifiers: dict[str, threading.Event] = {}
        self._launch_results: dict[str, _LaunchResult] = {}
        self._busy: set[str] = set()
        self._controls: dict[str, tuple[int, str]] = {}
        # Monotonic times of recent failed launches, and until when launching is refused.
        self._failures: dict[str, list[float]] = {}
        self._backoff_until: dict[str, float] = {}
        self._auto_relaunch_times: dict[str, list[float]] = {}
        atexit.register(self.shutdown_all)

    @contextlib.contextmanager
    def exclusive(self, profile_name: str) -> Iterator[None]:
        """Hold a stopped profile's data dir; launches are refused meanwhile."""
        with self._lock:
            if profile_name in self._busy:
                raise ProfileBusyError(profile_name)
            proc = self._active_sessions.get(profile_name)
            if proc is not None and proc.poll() is None:
                raise ProfileBusyError(profile_name)
            self._busy.add(profile_name)
        try:
            yield
        finally:
            with self._lock:
                self._busy.discard(profile_name)

    def wait_for_launch(self, profile_name: str, timeout: float) -> tuple[bool, str | None]:
        """Block until the latest launch of a profile is ready or has failed.

        Returns (ok, error). A launch still pending after `timeout` reports
        (False, "timeout") while the browser keeps starting in the background.
        """
        with self._lock:
            result = self._launch_results.get(profile_name)
        if result is None:
            return False, "No launch in progress"
        if not result.settled.wait(timeout):
            return False, "timeout"
        return result.ok, result.error

    def launch_backoff(self, profile_name: str) -> float:
        """Seconds left before the API may launch a profile again after repeated failures."""
        with self._lock:
            until = self._backoff_until.get(profile_name)
            left = until - time.monotonic() if until is not None else 0.0
            if left <= 0:
                self._backoff_until.pop(profile_name, None)
                return 0.0
            return left

    def _note_launch(self, profile_name: str, ok: bool) -> None:
        with self._lock:
            if ok:
                self._failures.pop(profile_name, None)
                self._backoff_until.pop(profile_name, None)
                return
            if LAUNCH_FAILURE_LIMIT <= 0:
                return
            now = time.monotonic()
            recent = [
                t for t in self._failures.get(profile_name, []) if now - t < LAUNCH_FAILURE_WINDOW
            ]
            recent.append(now)
            if len(recent) < LAUNCH_FAILURE_LIMIT:
                self._failures[profile_name] = recent
                return
            self._failures.pop(profile_name, None)
            self._backoff_until[profile_name] = now + LAUNCH_BACKOFF
        logger.warning(
            "Profile %s failed to launch %d times within %ds; API launches refused for %ds",
            profile_name,
            LAUNCH_FAILURE_LIMIT,
            LAUNCH_FAILURE_WINDOW,
            LAUNCH_BACKOFF,
        )

    def _kill_orphans(self, profile_name: str, log_callback: Callable[[str], None]) -> None:
        """Free the data dir from browsers an earlier FoxProfile process left running."""
        try:
            killed = orphans.kill_orphans(profile_name, os.path.join(DATA_DIR, profile_name))
        except Exception:
            # Never block a launch on the clean-up; the browser reports its own error.
            logger.exception("Could not look for leftover processes of %s", profile_name)
            return
        if killed:
            log_callback(get_string("killed_orphans", name=profile_name, count=killed))

    def shutdown_all(self) -> None:
        with self._lock:
            for name, proc in list(self._active_sessions.items()):
                notifier = self._stop_notifiers.pop(name, None)
                if notifier:
                    notifier.set()
                terminate(proc, name)
            self._active_sessions.clear()
        logger.info("All browser sessions terminated")

    def start_thread(
        self,
        profile: Profile,
        log_callback: Callable[[str], None],
        on_start: Callable[[], None] | None = None,
        on_ready: Callable[[], None] | None = None,
        on_stop: Callable[[], None] | None = None,
    ) -> bool:
        """Launch a profile's browser in the background.

        Returns False, without calling any callback, when the profile already
        has a browser. Otherwise returns True and later calls on_ready or
        on_stop, also when spawning fails. Raises ProfileBusyError while
        another launch or a stopped-profile operation holds the profile.
        """
        with self._lock:
            if profile.name in self._active_sessions:
                return False
            if profile.name in self._busy:
                raise ProfileBusyError(profile.name)
            # Reserve the profile until the process is registered, so two
            # concurrent launches cannot both spawn a browser.
            self._busy.add(profile.name)

        stop_event = threading.Event()
        notify_lock = threading.Lock()
        result = _LaunchResult()

        def notify_stopped() -> None:
            with notify_lock:
                if stop_event.is_set():
                    return
                stop_event.set()
                result.settle(False, "Browser exited before it was ready")
                if not result.ok:
                    self._note_launch(profile.name, ok=False)
                with self._lock:
                    # A newer launch may already own this name; leave it alone.
                    if self._stop_notifiers.get(profile.name) is stop_event:
                        self._controls.pop(profile.name, None)
                        self._active_sessions.pop(profile.name, None)
                        self._stop_notifiers.pop(profile.name, None)
                log_callback(get_string("session_ended", name=profile.name))
                logger.info(f"Session ended for profile: {profile.name}")
                if on_stop:
                    on_stop()

        registered = False
        try:
            with self._lock:
                self._launch_results[profile.name] = result
            log_callback(get_string("starting_profile", name=profile.name, os=profile.os_type))
            logger.info(f"Starting browser for profile: {profile.name}")
            if on_start:
                on_start()

            try:
                self._kill_orphans(profile.name, log_callback)
                proc = spawn_browser(profile)
                with self._lock:
                    self._active_sessions[profile.name] = proc
                    self._stop_notifiers[profile.name] = stop_event
                    self._busy.discard(profile.name)
                    registered = True

                threading.Thread(
                    target=self._monitor_process,
                    args=(proc, profile, log_callback, on_ready, notify_stopped, result, on_start, on_stop),
                    daemon=True,
                ).start()
                threading.Thread(
                    target=wait_for_exit,
                    args=(proc, profile.name, notify_stopped),
                    daemon=True,
                ).start()
            except Exception as e:
                logger.exception(f"Error starting browser for {profile.name}: {e}")
                result.settle(False, str(e))
                self._note_launch(profile.name, ok=False)
                with self._lock:
                    self._busy.discard(profile.name)
                log_callback(get_string("error_starting", error=e))
                if on_stop:
                    on_stop()
        finally:
            # Never keep the reservation when a callback raised before the
            # process was registered; the profile would stay busy for good.
            if not registered:
                with self._lock:
                    self._busy.discard(profile.name)
        return True

    def stop_profile(self, profile_name: str, timeout: int = 2) -> bool:
        with self._lock:
            if profile_name not in self._active_sessions:
                return False
            proc = self._active_sessions.pop(profile_name)
            notifier = self._stop_notifiers.pop(profile_name, None)
            self._controls.pop(profile_name, None)
        if notifier:
            notifier.set()
        terminate(proc, profile_name, timeout)
        logger.info("Stopped browser for profile: %s", profile_name)
        return True

    def control(
        self,
        profile_name: str,
        action: str,
        params: dict[str, Any] | None = None,
        timeout: float = 60,
    ) -> Any:
        """Run a page action in a running profile's browser and return its result."""
        with self._lock:
            endpoint = self._controls.get(profile_name)
        if not self.is_running(profile_name):
            raise BrowserControlError("Browser is not running", status=409)
        if endpoint is None:
            # Process is up but has not announced its control channel yet.
            raise BrowserControlError("Browser is still starting", status=503)
        port, token = endpoint
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/action",
            data=json.dumps({"action": action, "params": params or {}}).encode(),
            headers={"Content-Type": "application/json", TOKEN_HEADER: token},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = json.loads(response.read())
        except urllib.error.HTTPError as e:
            body = json.loads(e.read() or b"{}")
            raise BrowserControlError(body.get("error", f"HTTP {e.code}"), status=e.code) from e
        except (urllib.error.URLError, TimeoutError) as e:
            raise BrowserControlError(f"Browser did not respond: {e}", status=504) from e
        return body["result"]

    def running_profile_names(self) -> set[str]:
        with self._lock:
            stale = [n for n, p in self._active_sessions.items() if p.poll() is not None]
            for n in stale:
                self._active_sessions.pop(n, None)
                self._stop_notifiers.pop(n, None)
                self._controls.pop(n, None)
            return set(self._active_sessions.keys())

    def running_count(self) -> int:
        return len(self.running_profile_names())

    def is_running(self, profile_name: str) -> bool:
        with self._lock:
            if profile_name not in self._active_sessions:
                return False
            if self._active_sessions[profile_name].poll() is None:
                return True
            del self._active_sessions[profile_name]
            self._stop_notifiers.pop(profile_name, None)
            self._controls.pop(profile_name, None)
            return False

    def _maybe_auto_relaunch(
        self,
        profile: Profile,
        reason: str,
        log_callback: Callable[[str], None],
        on_start: Callable[[], None] | None,
        on_ready: Callable[[], None] | None,
        on_stop: Callable[[], None] | None,
    ) -> None:
        if not AUTO_RELAUNCH_ON_CRASH:
            return
        now = time.monotonic()
        with self._lock:
            recent = [t for t in self._auto_relaunch_times.get(profile.name, []) if now - t < 600]
            if len(recent) >= 2:
                logger.warning(
                    "Skipping auto-relaunch for %s (hit 2 relaunches in 10m; last reason: %s)",
                    profile.name,
                    reason,
                )
                return
            recent.append(now)
            self._auto_relaunch_times[profile.name] = recent

        def _relaunch() -> None:
            time.sleep(3)
            if self.is_running(profile.name):
                return
            logger.warning("Auto-relaunching profile %s after driver crash (%s)", profile.name, reason)
            try:
                self.start_thread(profile, log_callback, on_start=on_start, on_ready=on_ready, on_stop=on_stop)
            except ProfileBusyError:
                logger.info("Auto-relaunch skipped for %s: profile is busy", profile.name)

        threading.Thread(target=_relaunch, daemon=True).start()

    def _monitor_process(
        self,
        proc: subprocess.Popen,
        profile: Profile,
        log_callback: Callable[[str], None],
        on_ready: Callable[[], None] | None,
        notify_stopped: Callable[[], None],
        result: _LaunchResult,
        on_start: Callable[[], None] | None = None,
        on_stop: Callable[[], None] | None = None,
    ) -> None:
        name = profile.name
        ready_notified = False
        crash_reason: str | None = None
        try:
            if proc.stdout is None:
                return
            for line in iter(proc.stdout.readline, ""):
                msg = line.strip()
                if not msg:
                    continue
                if msg.startswith("CONTROL:"):
                    # Holds the control token: never log this line.
                    _, port, token = msg.split(":", 2)
                    with self._lock:
                        self._controls[name] = (int(port), token)
                    continue
                if msg == "BROWSER_STARTED":
                    result.settle(True)
                    self._note_launch(name, ok=True)
                    if not ready_notified:
                        ready_notified = True
                        if on_ready:
                            on_ready()
                    log_callback(get_string("browser_started"))
                    logger.info("Browser started for profile: %s", name)
                    continue
                if msg == "BROWSER_CLOSED":
                    with self._lock:
                        user_stopped = name not in self._stop_notifiers
                    if crash_reason and not user_stopped:
                        logger.warning(
                            "Browser close detected abnormally (driver crash) for profile %s: %s",
                            name,
                            crash_reason,
                        )
                    else:
                        logger.info("Browser close detected for profile: %s", name)
                    notify_stopped()
                    terminate(proc, name, timeout=1)
                    if crash_reason and not user_stopped:
                        self._maybe_auto_relaunch(profile, crash_reason, log_callback, on_start, on_ready, on_stop)
                    continue
                if msg.startswith("LAUNCH_FAILED:") or msg == "LAUNCH_CANCELLED":
                    result.settle(False, msg.removeprefix("LAUNCH_FAILED:").strip())
                    log_callback(f"[{name}] {msg}")
                    logger.warning("Launch failed for profile %s: %s", name, msg)
                    notify_stopped()
                    terminate(proc, name, timeout=1)
                    break
                if msg.startswith("Playwright driver stopped:"):
                    crash_reason = msg.removeprefix("Playwright driver stopped:").strip() or "driver stopped"
                    logger.warning("[%s] %s", name, msg)
                    log_callback(f"[{name}] {msg}")
                    continue
                if any(k in msg for k in ("TypeError:", "Cannot read properties", "Connection closed while reading from the driver")):
                    if crash_reason is None:
                        crash_reason = msg[:200]
                    logger.warning("[%s] driver stderr: %s", name, msg[:400])
                    log_callback(f"[{name}] {msg[:400]}")
                    continue
                if msg.startswith(_NOISY_PREFIXES):
                    logger.debug("[%s] %s", name, msg)
                    continue
                if len(msg) > 400:
                    msg = msg[:400] + "..."
                log_callback(f"[{name}] {msg}")
                logger.debug("[%s] %s", name, msg)
        except Exception as e:
            logger.exception("Monitor error for profile %s: %s", name, e)
            log_callback(f"[{name}] Monitor error: {e}")
        finally:
            if proc.stdout is not None:
                with contextlib.suppress(Exception):
                    proc.stdout.close()
