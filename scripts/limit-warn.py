#!/usr/bin/env python3
"""limit-warn.py — предупреждение о лимите подписки заранее для агентов на Grok и на GPT (курс, 04.12.2026).

На Claude такое предупреждение ставится в уроке 5. На Grok и GPT лимит раньше кончался молча: ученица узнавала,
когда все агенты разом замолкали. Раз в полчаса программа смотрит, сколько лимита потрачено, и когда потрачено
THRESHOLD (80) % — техспец один раз пишет владельцу в Telegram, когда лимит обновится. Одно сообщение на каждый
лимит до его обновления, без повторов.

Откуда берутся цифры:
  Grok — та же служба Cursor, которой пользуется сама программа агентов (DashboardService/GetCurrentPeriodUsage):
         процент недельного запаса и дата обновления. Вход — /root/.config/cursor/auth.json.
  GPT  — так же, как спрашивает сам Hermes (его команда /usage): chatgpt.com/backend-api/wham/usage с входом
         агента в ChatGPT из ~/.hermes/auth.json — окна «на ближайшие часы» и «на неделю», процент и время обновления.

  python3 limit-warn.py           # проверить и, если пора, предупредить
  python3 limit-warn.py --status  # только показать, сколько потрачено (ничего не отправляет)
"""
import json
import os
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ROOT = os.environ.get("LIMIT_ROOT", "")  # tests only
THRESHOLD = float(os.environ.get("LIMIT_THRESHOLD", "80"))
TZ = os.environ.get("LIMIT_TZ", "Europe/Moscow")
STATE = os.environ.get("LIMIT_STATE", ROOT + "/var/lib/limit-warn/state.json")
CURSOR_AUTH = ROOT + "/root/.config/cursor/auth.json"
CURSOR_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
HERMES_AUTH = ROOT + "/root/.hermes/auth.json"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"

WINDOW_RU = {"weekly": "недельного", "week": "недельного", "session": "ближайшего (на несколько часов)"}


def read_env(path):
    out = {}
    try:
        for line in open(path, encoding="utf-8"):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip().strip("'\"")
    except OSError:
        pass
    return out


def grok_running():
    """A team moved back from Grok keeps its old bridge folder — warn about Grok only while a bridge is running."""
    if ROOT:
        return os.path.exists(ROOT + "/grok-running")  # tests
    r = subprocess.run(["systemctl", "list-units", "--state=active", "--plain", "--no-legend", "grok-bridge@*"],
                       capture_output=True, text=True)
    return bool(r.stdout.strip())


def grok_windows():
    """[(route, label, percent, reset_epoch)] from Cursor, or [] if this server has no Grok team."""
    if not os.path.isfile(CURSOR_AUTH) or not os.path.isdir(ROOT + "/root/grok-bridge") or not grok_running():
        return []
    tok = json.load(open(CURSOR_AUTH)).get("accessToken", "")
    req = urllib.request.Request(CURSOR_URL, data=b"{}", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {tok}", "Connect-Protocol-Version": "1"})
    data = json.load(urllib.request.urlopen(req, timeout=20))
    pct = float(data.get("planUsage", {}).get("totalPercentUsed", 0) or 0)
    reset = int(data.get("billingCycleEnd", 0) or 0) / 1000
    return [("grok", "weekly", pct, reset)]


def gpt_running():
    """Warn about ChatGPT only while the Hermes gateway (the agents on GPT) is running."""
    if ROOT:
        return os.path.exists(ROOT + "/gpt-running")  # tests
    r = subprocess.run(["pgrep", "-f", "hermes.*gateway"], capture_output=True, text=True)
    return bool(r.stdout.strip())


def gpt_windows():
    """ChatGPT usage the same way Hermes asks for it (/usage): GET chatgpt.com/backend-api/wham/usage with the
    agent's own ChatGPT login from ~/.hermes/auth.json. Windows: primary = ближайшие часы, secondary = неделя."""
    if not os.path.isfile(HERMES_AUTH) or not gpt_running():
        return []
    a = json.load(open(HERMES_AUTH))
    tok = (a.get("providers", {}).get("openai-codex", {}).get("tokens", {}) or {}).get("access_token")
    if not tok:
        pool = a.get("credential_pool", {}).get("openai-codex") or [{}]
        tok = pool[0].get("access_token")
    if not tok:
        return []
    req = urllib.request.Request(CODEX_USAGE_URL, headers={
        "Authorization": f"Bearer {tok}", "Accept": "application/json", "User-Agent": "codex-cli"})
    rl = (json.load(urllib.request.urlopen(req, timeout=20)) or {}).get("rate_limit") or {}
    out = []
    for key, label in (("primary_window", "session"), ("secondary_window", "weekly")):
        w = rl.get(key) or {}
        if w.get("used_percent") is not None:
            out.append(("gpt", label, float(w["used_percent"]), float(w.get("reset_at") or 0)))
    return out


def bot_for(route):
    """(token, chat) of the techspec's bot for this route."""
    if route == "grok":
        bridge = ROOT + "/root/grok-bridge"
        names = (["techspec.env"] + sorted(f for f in os.listdir(bridge) if f.endswith(".env"))) if os.path.isdir(bridge) else []
        for n in names:
            e = read_env(os.path.join(bridge, n))
            if e.get("TELEGRAM_BOT_TOKEN") and e.get("ALLOWED_CHAT"):
                return e["TELEGRAM_BOT_TOKEN"], e["ALLOWED_CHAT"].split(",")[0].strip()
    if route == "gpt":
        e = read_env(ROOT + "/root/.hermes/.env")
        if e.get("TELEGRAM_BOT_TOKEN") and e.get("TELEGRAM_ALLOWED_USERS"):
            return e["TELEGRAM_BOT_TOKEN"], e["TELEGRAM_ALLOWED_USERS"].split(",")[0].strip()
    return None, None


def when(reset):
    try:
        from zoneinfo import ZoneInfo
        d = datetime.fromtimestamp(reset, ZoneInfo(TZ))
    except Exception:
        d = datetime.fromtimestamp(reset, timezone.utc)
    city = "по Москве" if TZ == "Europe/Moscow" else f"({TZ})"
    return d.strftime("%d.%m в %H:%M ") + city


def message(route, label, pct, reset):
    plan = "Grok" if route == "grok" else "ChatGPT"
    kind = WINDOW_RU.get(label, "")
    where = "grok.com/dashboard/usage" if route == "grok" else "ChatGPT → Настройки → Использование"
    return (f"Потрачено {int(pct)}% {kind} лимита подписки {plan}. Он общий на всех агентов: когда кончится, "
            f"замолчим все сразу. Обновится {when(reset)}. Большие задачи — монтаж, новые агенты, подключения — "
            f"лучше отложить до обновления. Остаток видно здесь: {where}.")


def send(token, chat, text):
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20)


def load_state():
    try:
        return json.load(open(STATE))
    except (OSError, ValueError):
        return {}


def save_state(state):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    now = time.time()
    state = {k: v for k, v in state.items() if v.get("reset", 0) > now - 86400}  # forget windows that are over
    json.dump(state, open(STATE, "w"))


def run(status_only=False, fetchers=(grok_windows, gpt_windows), sender=send):
    windows = []
    for f in fetchers:
        try:
            windows += f()
        except Exception as e:  # one route failing must not stop the other
            print(f"не получилось узнать лимит ({f.__name__}): {e}", file=sys.stderr)
    if status_only:
        for route, label, pct, reset in windows:
            print(f"{route}: {label} — потрачено {pct:.0f}%, обновится {when(reset)}")
        if not windows:
            print("На этом сервере нет агентов на Grok или GPT — следить не за чем.")
        return []
    state, sent = load_state(), []
    for route, label, pct, reset in windows:
        key = f"{route}:{label}:{int(reset)}"
        # one warning per window: the reset time comes back a few seconds different on every check (GPT counts it
        # from «now»), so a window already warned about is matched by route+label and a reset within 2 hours
        same = any(k.startswith(f"{route}:{label}:") and abs(v.get("reset", 0) - reset) < 7200 for k, v in state.items())
        if pct < THRESHOLD or same:
            continue
        token, chat = bot_for(route)
        if not token:
            print(f"не нашёл бота техспеца для {route}", file=sys.stderr)
            continue
        sender(token, chat, message(route, label, pct, reset))
        state[key] = {"reset": reset, "sent": time.time(), "pct": pct}
        sent.append(key)
    save_state(state)
    return sent


if __name__ == "__main__":
    run(status_only="--status" in sys.argv)
