# -*- coding: utf-8 -*-
"""Dung chung cho an toan tai khoan Facebook (cooldown khi checkpoint, su kien Telegram, dryrun guard, ghi JSON atomic)."""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fanpage_jobs import DATA_DIR

# Ma thoat dung chung (tranh trung voi EXIT_DAILY_LIMIT = 7 cua YouTube)
EXIT_COOLDOWN = 6
EXIT_UNCERTAIN = 8
EXIT_DRYRUN_REQUIRED = 10

COOLDOWN_FILE = DATA_DIR / "fb_cooldown.json"
EVENTS_FILE = DATA_DIR / "auto_post_events.jsonl"
CONFIG_FILE = DATA_DIR / "fb_personal.json"
DRYRUN_MARKER_FILE = DATA_DIR / "fb_personal_dryrun_ok.json"
STOP_FILE = DATA_DIR / "fb_personal.STOP"

LOCK_TIMEOUT_SECONDS = 2.0
LOCK_STALE_SECONDS = 60.0

_FILE_LOCK = threading.Lock()


def _log_warn(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] [fb_safety] {msg}", flush=True)


def atomic_write_json(path: Path, data: Any, indent: int = 1) -> None:
    """Ghi file JSON an toan (ghi ra file tam theo PID/thread roi os.replace)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=indent), encoding="utf-8")
    os.replace(tmp, path)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_stale_lock(lock_path: Path) -> bool:
    try:
        st = lock_path.stat()
    except OSError:
        return False
    if time.time() - st.st_mtime > LOCK_STALE_SECONDS:
        return True
    try:
        raw = lock_path.read_text(encoding="utf-8", errors="ignore").strip()
        if raw.isdigit() and not _pid_alive(int(raw)):
            return True
    except OSError:
        pass
    return False


def _acquire_lockfile(lock_path: Path, timeout_s: float = LOCK_TIMEOUT_SECONDS) -> bool:
    deadline = time.time() + timeout_s
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    while time.time() < deadline:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, str(os.getpid()).encode("ascii"))
            finally:
                os.close(fd)
            return True
        except FileExistsError:
            if _is_stale_lock(lock_path):
                lock_path.unlink(missing_ok=True)
                continue
            time.sleep(0.05)
        except OSError:
            return False
    return False


def _load_cooldowns_safe() -> tuple[dict[str, dict[str, Any]], str]:
    """Doc fb_cooldown.json khong can lock. Tra (data, loi). File khong ton tai -> ({}, '')."""
    if not COOLDOWN_FILE.exists():
        return {}, ""
    try:
        raw = COOLDOWN_FILE.read_text(encoding="utf-8")
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}, f"{COOLDOWN_FILE.name} khong phai dict"
        return data, ""
    except (OSError, ValueError) as exc:
        return {}, f"khong doc duoc {COOLDOWN_FILE.name}: {exc}"


def is_in_cooldown(profile: str) -> tuple[bool, str]:
    """Kiem tra cooldown khong can lock. Fail-closed neu file cooldown ton tai nhung bi hong."""
    data, err = _load_cooldowns_safe()
    if err:
        _log_warn(f"CANH BAO {err} -> chan an toan (fail-closed)")
        return True, f"cooldown fail-closed ({err})"
    rec = data.get(profile)
    if not isinstance(rec, dict):
        return False, ""
    until_str = rec.get("until") or ""
    try:
        until = datetime.fromisoformat(until_str)
    except ValueError:
        return True, "cooldown fail-closed (moc thoi gian hong)"
    if datetime.now() < until:
        return True, f"cooldown den {until_str[:16].replace('T', ' ')} ({rec.get('reason') or 'safety'})"
    return False, ""


def set_cooldown(profile: str, reason: str, hours: float = 48.0) -> str:
    """Dat co cooldown 24-72h. Khong bao gio bi chan boi lockfile; ghi du phong neu lock timeout."""
    hours = min(72.0, max(24.0, float(hours)))
    until = (datetime.now() + timedelta(hours=hours)).isoformat(timespec="minutes")
    lock_path = COOLDOWN_FILE.with_name(COOLDOWN_FILE.name + ".lock")
    with _FILE_LOCK:
        got_lock = _acquire_lockfile(lock_path)
        if not got_lock:
            _log_warn(f"Khong lay duoc lock {lock_path.name} sau {LOCK_TIMEOUT_SECONDS}s -> van ghi cooldown du phong")
        try:
            data, _ = _load_cooldowns_safe()
            data[profile] = {
                "until": until,
                "reason": reason[:200],
                "at": datetime.now().isoformat(timespec="minutes"),
            }
            atomic_write_json(COOLDOWN_FILE, data)
            return until
        except OSError as exc:
            _log_warn(f"LOI ghi cooldown cho '{profile}' vao {COOLDOWN_FILE}: {exc}")
            return ""
        finally:
            if got_lock:
                lock_path.unlink(missing_ok=True)


def cooldown_hours_for(profile: str, default: float = 48.0) -> float:
    """Doc cooldown_hours tu data/fb_personal.json neu co, kep trong 24-72h."""
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        return default
    val = default
    if isinstance(raw.get("_default"), dict) and "cooldown_hours" in raw["_default"]:
        val = raw["_default"]["cooldown_hours"]
    if isinstance(raw.get(profile), dict) and "cooldown_hours" in raw[profile]:
        val = raw[profile]["cooldown_hours"]
    try:
        return min(72.0, max(24.0, float(val)))
    except (TypeError, ValueError):
        return default


def emit_alert(
    profile: str,
    video_name: str,
    result: str,
    detail: str,
    target: str = "fb_personal",
) -> None:
    """Ghi su kien vao auto_post_events.jsonl khong can lock; loi ghi chi canh bao, khong lam sap luong."""
    try:
        EVENTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        row = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "profile": profile,
            "holder": profile,
            "file": video_name,
            "target": target,
            "result": result,
            "detail": detail[:250],
            "url": "",
        }
        with EVENTS_FILE.open("a", encoding="utf-8") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except OSError as exc:
        _log_warn(f"Khong ghi duoc su kien '{result}' vao {EVENTS_FILE}: {exc}")


def is_emergency_stopped() -> bool:
    """Cong tac khan cap: ton tai file data/fb_personal.STOP -> dung moi tac vu fb_personal."""
    return STOP_FILE.exists()


def config_signature(
    mode: str,
    privacy: str,
    selectors: dict[str, Any] | None = None,
    media_type: str = "video",
) -> str:
    """Bam cau hinh mode + privacy + selector chinh de rang buoc marker dry-run."""
    sel_part = ""
    if isinstance(selectors, dict):
        keys = ("post_btn", "post_btn_dialog", "privacy_trigger", "caption_box")
        if media_type != "video":
            keys = keys + ("feed_open_btn", "file_input")
        sel_part = "|".join(str(selectors.get(k) or "") for k in keys)
    raw = f"{mode}|{privacy}|{sel_part}" if media_type == "video" else f"{media_type}|{mode}|{privacy}|{sel_part}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def record_dryrun_ok(
    profile: str,
    mode: str,
    privacy: str,
    sig: str,
    media_type: str = "video",
) -> None:
    """Ghi marker dry-run thanh cong cho profile + loai noi dung + cau hinh hien tai."""
    try:
        data = json.loads(DRYRUN_MARKER_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except (OSError, ValueError):
        data = {}
    key = profile if media_type == "video" else f"{profile}|{media_type}"
    data[key] = {
        "at": datetime.now().isoformat(timespec="minutes"),
        "mode": mode,
        "privacy": privacy,
        "sig": sig,
    }
    atomic_write_json(DRYRUN_MARKER_FILE, data)


def check_dryrun_marker(
    profile: str,
    mode: str,
    privacy: str,
    sig: str,
    max_age_hours: float = 48.0,
    media_type: str = "video",
) -> tuple[bool, str]:
    """Kiem tra da co dry-run dat cho dung profile/loai/mode/privacy/selector chua (max_age_hours<=0: khong het han)."""
    try:
        data = json.loads(DRYRUN_MARKER_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False, "chua co dry-run dat gan day cho cau hinh nay"
    key = profile if media_type == "video" else f"{profile}|{media_type}"
    rec = data.get(key) if isinstance(data, dict) else None
    if not isinstance(rec, dict):
        return False, "chua co dry-run dat gan day cho cau hinh nay"
    if rec.get("mode") != mode or rec.get("privacy") != privacy or (sig and rec.get("sig") != sig):
        return False, "chua co dry-run dat gan day cho cau hinh nay (khac mode/privacy/selector)"
    try:
        at = datetime.fromisoformat(str(rec.get("at") or ""))
    except ValueError:
        return False, "marker dry-run hong"
    if max_age_hours is not None and float(max_age_hours) > 0:
        if datetime.now() - at > timedelta(hours=max(1.0, float(max_age_hours))):
            return False, f"marker dry-run da qua {max_age_hours:g}h"
    return True, ""
