#!/usr/bin/env python3
"""Warn the owner when Google AI Pro (Antigravity) usage reaches 80% — once per reset window.

Reads `agy usage` (with SSH_CONNECTION=1 so headless Linux reads the token file directly):
  Gemini Models          Weekly Limit Remaining     78%   2026-12-23 14:10 UTC
  Gemini Models          Five Hour Limit Remaining  92%   2026-12-22 05:34 UTC

Since `agy usage` reports REMAINING percent, used_pct = 100 - remaining_pct.
When used_pct >= THRESHOLD (default 80), sends ONE Telegram warning via the first agent
(preferring techspec) with the reset time converted to the owner's timezone.

Usage:
  python3 limit-warn-google.py           # check and alert if >= 80%
  python3 limit-warn-google.py --status  # print current usage without alerting
"""
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

THRESHOLD = float(os.environ.get("LIMIT_THRESHOLD", "80"))
BRIDGE_DIR = os.environ.get("GOOGLE_BRIDGE_DIR", "/root/google-bridge")
TEAM_CONFIG = os.environ.get("GOOGLE_TEAM_CONFIG", "/etc/google-team.json")
STATE_FILE = os.environ.get("LIMIT_STATE", "/var/lib/limit-warn/google-state.json")
DEFAULT_TZ = os.environ.get("LIMIT_TZ", "Europe/Moscow")

WINDOW_RU = {
    "weekly": "недельного",
    "five_hour": "5-часового",
}


def resolve_agy_bin(override=None):
    for p in (
        override or os.environ.get("AGY_BIN", ""),
        os.path.expanduser("~/.local/bin/agy"),
        "/usr/local/bin/agy",
        "/opt/agy-test/agy",
        shutil.which("agy") or "",
    ):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return os.path.expanduser("~/.local/bin/agy")


def parse_agy_usage(output):
    """Parse `agy usage` stdout into [(window_key, used_pct, remaining_pct, reset_utc_str)]."""
    results = []
    # Strip ANSI/carriage-return spinner artefacts
    cleaned = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", output or "")
    cleaned = cleaned.replace("\r", "\n")
    for line in cleaned.splitlines():
        if not line.strip().startswith("Gemini Models"):
            continue
        m = re.search(
            r"Gemini Models\s+(Weekly|Five Hour)\s+Limit Remaining\s+(\d+(?:\.\d+)?)%\s*(.*)",
            line.strip(),
            re.I,
        )
        if not m:
            continue
        kind = "weekly" if m.group(1).lower() == "weekly" else "five_hour"
        rem = float(m.group(2))
        used = max(0.0, min(100.0, 100.0 - rem))
        reset_raw = m.group(3).strip()
        results.append((kind, used, rem, reset_raw))
    return results


def format_reset(reset_utc_str, tz_name):
    """Convert '2026-12-23 14:10 UTC' or '2026-12-23T14:10:46Z' into a human-readable local string in tz_name."""
    if not reset_utc_str:
        return "по расписанию Google"
    raw = reset_utc_str.strip()
    dt_utc = None
    m = re.match(r"(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})(?::\d{2})?\s*(?:UTC|Z)\b", raw)
    if m:
        dt_utc = datetime.strptime(f"{m.group(1)} {m.group(2)}", "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    if dt_utc is None:
        return raw
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("Europe/Moscow")
    loc = dt_utc.astimezone(tz)
    months = ["янв", "фев", "мар", "апр", "мая", "июн", "июл", "авг", "сен", "окт", "ноя", "дек"]
    return f"{loc.day} {months[loc.month - 1]} в {loc.strftime('%H:%M')} ({tz_name})"


def owner_tz():
    try:
        cfg = json.load(open(TEAM_CONFIG, encoding="utf-8"))
        if cfg.get("owner_tz"):
            return cfg["owner_tz"]
    except (OSError, ValueError):
        pass
    return DEFAULT_TZ


def read_env(path):
    out = {}
    try:
        for line in open(path, encoding="utf-8"):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def pick_notifier_env(bridge_dir=None):
    """Pick the techspec (or first available) bot env for sending the owner a limit warning."""
    bdir = bridge_dir or BRIDGE_DIR
    if not os.path.isdir(bdir):
        return None
    envs = sorted(f for f in os.listdir(bdir) if f.endswith(".env"))
    preferred = [f for f in envs if any(k in f for k in ("techspec", "architect", "coder", "denis"))]
    for fname in preferred + envs:
        data = read_env(os.path.join(bdir, fname))
        if data.get("TELEGRAM_BOT_TOKEN") and data.get("ALLOWED_CHAT"):
            chat = data["ALLOWED_CHAT"].split(",")[0].strip()
            if chat:
                return data["TELEGRAM_BOT_TOKEN"], chat
    return None


def load_state(path=None):
    p = path or STATE_FILE
    try:
        return json.load(open(p, encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state, path=None):
    p = path or STATE_FILE
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    os.replace(tmp, p)


def send_telegram(token, chat_id, text):
    data = urllib.parse.urlencode({"chat_id": chat_id, "text": text}).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=data)
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.status == 200


def fetch_usage(agy_bin=None):
    exe = resolve_agy_bin(agy_bin)
    # Depending on how `agy login` was originally run (with or without SSH_CONNECTION), the token
    # may live either in the file store (SSH_CONNECTION=1) or in the session keyring (unset).
    env_no_ssh = {k: v for k, v in os.environ.items() if k not in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")}
    env_ssh = dict(env_no_ssh, SSH_CONNECTION="1")
    last = (1, "")
    for env in (env_ssh, env_no_ssh):
        r = subprocess.run([exe, "usage"], capture_output=True, text=True, timeout=45, env=env)
        text = r.stdout + "\n" + r.stderr
        if r.returncode == 0 and "Gemini Models" in text:
            return r.returncode, text
        last = (r.returncode, text)
    return last


def check_and_warn(status_only=False, usage_text=None, state_path=None, bridge_dir=None, sender=None, tz_name=None):
    if usage_text is None:
        rc, usage_text = fetch_usage()
        if rc != 0 and "Gemini Models" not in usage_text:
            print("ОШИБКА проверки лимита Google:", usage_text.strip()[:300])
            return 1
    windows = parse_agy_usage(usage_text)
    if not windows:
        print("Не удалось прочитать лимиты Google (возможно, вход не выполнен).")
        return 1
    tz = tz_name or owner_tz()
    state = load_state(state_path)
    alerts = []
    for kind, used, rem, reset_raw in windows:
        reset_human = format_reset(reset_raw, tz)
        if status_only:
            print(f"Google Gemini ({WINDOW_RU[kind]}): потрачено {used:.0f}%, осталось {rem:.0f}%, обновление: {reset_human}")
            continue
        state_key = f"google:{kind}"
        window_id = reset_raw or "unknown"
        if used >= THRESHOLD:
            if state.get(state_key) != window_id:
                msg = (
                    f"Внимание: израсходовано {used:.0f}% {WINDOW_RU[kind]} лимита Google Gemini "
                    f"(осталось {rem:.0f}%). Лимит обновится {reset_human}."
                )
                alerts.append((state_key, window_id, msg))
        else:
            # Usage dropped below threshold (new window) — clear old mark
            if state_key in state and state.get(state_key) != window_id:
                del state[state_key]
    if status_only:
        return 0
    if alerts:
        send_fn = sender or send_telegram
        notifier = pick_notifier_env(bridge_dir) if sender is None else ("TEST_TOKEN", "TEST_CHAT")
        if notifier:
            token, chat = notifier
            for state_key, window_id, msg in alerts:
                try:
                    if send_fn(token, chat, msg):
                        state[state_key] = window_id
                except Exception as e:
                    print(f"Не удалось отправить предупреждение ({type(e).__name__})")
    save_state(state, state_path)
    return 0


def main(argv=None):
    status_only = "--status" in (argv if argv is not None else sys.argv[1:])
    return check_and_warn(status_only=status_only)


if __name__ == "__main__":
    sys.exit(main())
