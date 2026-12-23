#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Watchdog doc lap cho Muse2Tele tren VPS:
- Giam sat 3 service: foxprofile (src.server + /api/v1/health), bot (muse_telebot.py), autopost (auto_post.py + heartbeat).
- Tu dong khoi dong lai service bi chet/treo (gioi han toi da 3 lan / 30 phut moi service de tranh lap vo han).
- Theo doi dong log moi de bao loi nghiem trong (Traceback, Playwright driver crash, checkpoint, 409...).
- Gui canh bao thang qua Telegram Bot API vao nhom XuongFilm (hoat dong ke ca khi muse_telebot.py da chet).

Lenh su dung:
  python3 watchdog.py check
  python3 watchdog.py status
  python3 watchdog.py start|stop|restart <foxprofile|bot|autopost|all>
  python3 watchdog.py test-alert
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path

APP_DIR = Path(os.environ.get("MUSE2TELE_DIR", "/opt/Muse2Tele"))
VENV_PY = APP_DIR / ".venv" / "bin" / "python"
ENV_FILE = APP_DIR / ".env"
LOG_DIR = APP_DIR / "logs_vps"
STATE_FILE = LOG_DIR / "watchdog_state.json"
WATCHDOG_LOG = LOG_DIR / "watchdog.log"

AUTOPOST_STATUS_FILE = APP_DIR / "social_post" / "data" / "auto_post_status.json"
BOT_STATE_FILE = APP_DIR / "muse_telebot" / "muse_telebot_state.json"

MAX_RESTARTS_WINDOW = 3
RESTART_WINDOW_SEC = 30 * 60
ALERT_COOLDOWN_SEC = 30 * 60
AUTOPOST_STALE_SEC = 15 * 60

CRITICAL_PATTERNS = [
    ("playwright_crash", re.compile(r"Playwright driver stopped|Connection closed while reading from the driver|_getChildFrames", re.I)),
    ("checkpoint", re.compile(r"checkpoint|DUNG AN TOAN|KHONG CHAC CHAN|verify your identity", re.I)),
    ("tg_conflict", re.compile(r"Error code: 409|Terminated by other getUpdates", re.I)),
    ("traceback", re.compile(r"Traceback \(most recent call last\)", re.I)),
]

SERVICES = {
    "foxprofile": {
        "label": "FoxProfile (src.server)",
        "pattern": r"src\.server",
        "cwd": APP_DIR / "foxprofile" / "repo",
        "cmd": [str(VENV_PY), "-m", "src.server"],
        "log": LOG_DIR / "foxprofile.log",
    },
    "bot": {
        "label": "Muse2Tele Bot (muse_telebot.py)",
        "pattern": r"muse_telebot\.py",
        "cwd": APP_DIR / "muse_telebot",
        "cmd": [str(VENV_PY), "muse_telebot.py"],
        "log": LOG_DIR / "bot.log",
    },
    "autopost": {
        "label": "AutoPost (auto_post.py)",
        "pattern": r"auto_post\.py",
        "cwd": APP_DIR / "social_post",
        "cmd": [str(VENV_PY), "auto_post.py"],
        "log": LOG_DIR / "autopost.log",
    },
}


def log(msg: str) -> None:
    line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with WATCHDOG_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass


def load_env() -> dict[str, str]:
    env = dict(os.environ)
    if ENV_FILE.is_file():
        for raw in ENV_FILE.read_text(encoding="utf-8", errors="replace").splitlines():
            s = raw.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            env.setdefault(k, v)
    env.setdefault("FOXPROFILE_API_HOST", "127.0.0.1")
    env.setdefault("FOXPROFILE_API_PORT", "8090")
    return env


def load_state() -> dict:
    try:
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict) -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def get_telegram_target(env: dict[str, str]) -> tuple[str, str]:
    token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = env.get("WATCHDOG_CHAT_ID", "").strip()
    if not chat_id and BOT_STATE_FILE.is_file():
        try:
            d = json.loads(BOT_STATE_FILE.read_text(encoding="utf-8"))
            gid = d.get("group_id") or d.get("group")
            if gid:
                chat_id = str(gid)
            elif isinstance(d.get("teams"), dict):
                for t in d["teams"].values():
                    if isinstance(t, dict) and t.get("group"):
                        chat_id = str(t["group"])
                        break
        except (OSError, ValueError):
            pass
    return token, chat_id


def send_telegram(text: str, env: dict[str, str] | None = None) -> bool:
    env = env or load_env()
    token, chat_id = get_telegram_target(env)
    if not token or not chat_id:
        log("WATCHDOG: thieu TELEGRAM_BOT_TOKEN hoac group_id de gui canh bao")
        return False
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text[:3800],
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    req = urllib.request.Request(url, data=payload, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        log(f"WATCHDOG: khong gui duoc Telegram: {exc}")
        return False


def find_pids(service_key: str) -> list[int]:
    spec = SERVICES[service_key]
    pat = re.compile(spec["pattern"])
    my_pid = os.getpid()
    pids: list[int] = []
    try:
        out = subprocess.check_output(["ps", "-eo", "pid,args"], text=True, timeout=5)
    except Exception:
        return []
    for line in out.splitlines()[1:]:
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        cmd = parts[1]
        if pid == my_pid or "watchdog.py" in cmd:
            continue
        if str(VENV_PY) in cmd and pat.search(cmd):
            pids.append(pid)
    return pids


def check_foxprofile_health(env: dict[str, str]) -> tuple[bool, str]:
    port = env.get("FOXPROFILE_API_PORT", "8090")
    url = f"http://127.0.0.1:{port}/api/v1/health"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return (200 <= resp.status < 300), f"HTTP {resp.status}"
    except Exception as exc:
        return False, str(exc)


def check_autopost_heartbeat() -> tuple[bool, str]:
    if not AUTOPOST_STATUS_FILE.is_file():
        return True, "no status file"
    try:
        d = json.loads(AUTOPOST_STATUS_FILE.read_text(encoding="utf-8"))
        at_str = str(d.get("at") or "")
        cur = str(d.get("current") or "")
        if not at_str:
            return True, "empty at"
        at = datetime.fromisoformat(at_str)
        age = (datetime.now() - at).total_seconds()
        if age > AUTOPOST_STALE_SEC and not cur:
            return False, f"treo {int(age)}s (at={at_str})"
        return True, f"age={int(age)}s cur={cur!r}"
    except Exception as exc:
        return True, f"read err: {exc}"


def check_service(service_key: str, env: dict[str, str]) -> tuple[bool, str, list[int]]:
    pids = find_pids(service_key)
    if not pids:
        return False, "khong co tien trinh dang chay", []
    if service_key == "foxprofile":
        ok, msg = check_foxprofile_health(env)
        if not ok:
            return False, f"API health loi ({msg})", pids
        return True, f"PID {pids}, {msg}", pids
    if service_key == "autopost":
        ok, msg = check_autopost_heartbeat()
        if not ok:
            return False, f"heartbeat {msg}", pids
        return True, f"PID {pids}, {msg}", pids
    return True, f"PID {pids}", pids


def stop_service(service_key: str) -> list[int]:
    pids = find_pids(service_key)
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    deadline = time.time() + 10
    while time.time() < deadline:
        alive = [p for p in pids if p in find_pids(service_key)]
        if not alive:
            break
        time.sleep(0.5)
    for pid in [p for p in pids if p in find_pids(service_key)]:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    return pids


def start_service(service_key: str, env: dict[str, str]) -> int:
    spec = SERVICES[service_key]
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_f = spec["log"].open("a", encoding="utf-8")
    proc = subprocess.Popen(
        spec["cmd"],
        cwd=str(spec["cwd"]),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_f,
        stderr=subprocess.STDOUT,
        start_new_session=True,
        close_fds=True,
    )
    time.sleep(2)
    return proc.pid


def restart_service(service_key: str, env: dict[str, str]) -> tuple[bool, str]:
    stop_service(service_key)
    pid = start_service(service_key, env)
    ok, msg, _ = check_service(service_key, env)
    return ok, f"PID moi {pid} ({msg})"


def should_alert(state: dict, key: str, now: float) -> bool:
    alerts = state.setdefault("alerts", {})
    last = float(alerts.get(key) or 0)
    if now - last < ALERT_COOLDOWN_SEC:
        return False
    alerts[key] = now
    return True


def scan_logs(state: dict, env: dict[str, str], now: float) -> None:
    offsets = state.setdefault("log_offsets", {})
    for key, spec in SERVICES.items():
        path: Path = spec["log"]
        if not path.is_file():
            continue
        size = path.stat().st_size
        last = offsets.get(key)
        if last is None or size < last:
            offsets[key] = size
            continue
        if size == last:
            continue
        try:
            with path.open("rb") as f:
                f.seek(last)
                chunk = f.read(min(size - last, 64 * 1024))
        except OSError:
            continue
        offsets[key] = size
        text = chunk.decode("utf-8", errors="replace")
        for pat_name, rx in CRITICAL_PATTERNS:
            m = rx.search(text)
            if not m:
                continue
            alert_key = f"log:{key}:{pat_name}"
            if should_alert(state, alert_key, now):
                line = next((ln.strip() for ln in text.splitlines() if rx.search(ln)), m.group(0))
                send_telegram(
                    f"⚠️ Watchdog [{spec['label']}] phát hiện lỗi ({pat_name}):\n{line[:350]}",
                    env=env,
                )


def cmd_check() -> int:
    env = load_env()
    state = load_state()
    now = time.time()
    health_map = state.setdefault("health", {})
    restarts_map = state.setdefault("restarts", {})

    for key, spec in SERVICES.items():
        ok, msg, _ = check_service(key, env)
        was_ok = health_map.get(key, True)
        if ok:
            if not was_ok:
                send_telegram(f"✅ Watchdog: {spec['label']} đã hoạt động lại bình thường ({msg}).", env=env)
                log(f"RECOVERED {key}: {msg}")
            health_map[key] = True
            continue

        health_map[key] = False
        log(f"DOWN {key}: {msg}")
        hist = [t for t in restarts_map.get(key, []) if now - t < RESTART_WINDOW_SEC]
        if len(hist) < MAX_RESTARTS_WINDOW:
            hist.append(now)
            restarts_map[key] = hist
            r_ok, r_msg = restart_service(key, env)
            if r_ok:
                health_map[key] = True
                log(f"AUTO_RESTART OK {key}: {r_msg}")
                send_telegram(
                    f"⚠️ Watchdog: {spec['label']} gặp sự cố ({msg}) → đã TỰ KHỞI ĐỘNG LẠI thành công ({r_msg}).",
                    env=env,
                )
            else:
                log(f"AUTO_RESTART FAIL {key}: {r_msg}")
                if should_alert(state, f"down:{key}", now):
                    send_telegram(
                        f"🚨 Watchdog: {spec['label']} LỖI ({msg}). Đã thử khởi động lại ({len(hist)}/{MAX_RESTARTS_WINDOW}) nhưng CHƯA lên: {r_msg}",
                        env=env,
                    )
        else:
            restarts_map[key] = hist
            if should_alert(state, f"cap:{key}", now):
                send_telegram(
                    f"🚨 Watchdog: {spec['label']} lỗi liên tục, đã đạt giới hạn {MAX_RESTARTS_WINDOW} lần tự restart/30 phút ({msg}). Dừng tự restart để tránh lặp — cần kiểm tra tay!",
                    env=env,
                )

    scan_logs(state, env, now)
    save_state(state)
    return 0


def cmd_status() -> int:
    env = load_env()
    for key, spec in SERVICES.items():
        ok, msg, _ = check_service(key, env)
        print(f"{'OK  ' if ok else 'FAIL'} {key:<10} {spec['label']:<34} {msg}")
    return 0


def _targets(arg: str) -> list[str]:
    if arg == "all":
        return ["foxprofile", "bot", "autopost"]
    if arg in SERVICES:
        return [arg]
    raise SystemExit(f"Service khong hop le: {arg}. Chon: foxprofile | bot | autopost | all")


def main() -> None:
    action = sys.argv[1].lower() if len(sys.argv) > 1 else "status"
    env = load_env()
    if action == "check":
        sys.exit(cmd_check())
    if action == "status":
        sys.exit(cmd_status())
    if action == "test-alert":
        ok = send_telegram("✅ Watchdog test: kết nối cảnh báo Telegram hoạt động bình thường.", env=env)
        print("test-alert:", "OK" if ok else "FAIL")
        sys.exit(0 if ok else 1)
    if action in ("start", "stop", "restart"):
        if len(sys.argv) < 3:
            raise SystemExit(f"Dung: python3 watchdog.py {action} <foxprofile|bot|autopost|all>")
        for k in _targets(sys.argv[2].lower()):
            if action == "stop":
                pids = stop_service(k)
                print(f"Stopped {k}: {pids}")
            elif action == "start":
                if find_pids(k):
                    print(f"{k} already running: {find_pids(k)}")
                else:
                    pid = start_service(k, env)
                    print(f"Started {k}: PID {pid}")
            else:
                ok, msg = restart_service(k, env)
                print(f"Restart {k}: {'OK' if ok else 'FAIL'} — {msg}")
        sys.exit(0)
    raise SystemExit("Dung: python3 watchdog.py <check|status|start|stop|restart|test-alert> [service]")


if __name__ == "__main__":
    main()
