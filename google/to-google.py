#!/usr/bin/env python3
"""Move a student's team (from Claude, Grok/Cursor, or GPT/Hermes) onto Google Antigravity (`agy`),
or create a brand-new Google Antigravity agent from scratch (`new`).

Uses our battle-tested Telegram bridge (`grok_bridge.py` with BACKEND=agy, ACP protocol),
writes `AGENTS.md` (which `agy` loads automatically) plus `CLAUDE.md` mirror, embeds
`Environment=SSH_CONNECTION=1` into the systemd unit (required on headless Ubuntu 22.04),
migrates MCP servers into `~/.gemini/config/mcp_config.json` (`serverUrl` format),
installs 80% Google limit alerts (`limit-warn-google.py`), and keeps a 1-command `back` rollback.

Usage on the student's server (as root):
  to-google.py setup                            # install agy CLI, bridge, hourly sync, cleanup, limit-warn
  to-google.py login                            # print headless login command (`agy login --no-browser`)
  to-google.py check-login                      # verify Google login, non-RU region & Pro quota
  to-google.py plan [AGENT_DIR NAME]            # discover whole team (Claude/Grok/GPT) or inspect one agent
  to-google.py apply --all | AGENT_DIR NAME     # build Google agents (old team keeps running)
  to-google.py switch --all | NAME              # pause old engine(s), start google-bridge@*
  to-google.py check --all | NAME               # verify bots, bridges, AGENTS.md, and live agy reply
  to-google.py back --all | NAME                # instant rollback to previous engine (Claude/Grok/GPT)
  to-google.py new NAME BOT_TOKEN OWNER_ID [ИМЯ_АГЕНТА]
  to-google.py tz ЗОНА                          # owner timezone for the whole team
  to-google.py group NAME [CHAT_ID]             # curator mode in a Telegram group
  to-google.py github                           # add GitHub MCP to ~/.gemini/config/mcp_config.json
  to-google.py chatplace                        # add ChatPlace MCP (API key) to mcp_config.json
  to-google.py google                           # Gmail IMAP/SMTP + Google Calendar iCal
"""
import argparse
import datetime as dt
import glob
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import unicodedata
import urllib.request
from zoneinfo import ZoneInfo

KIT = os.path.dirname(os.path.abspath(__file__))
HOME = os.environ.get("GOOGLE_HOME", "/root")
BRIDGE = os.environ.get("GOOGLE_BRIDGE_DIR", "/root/google-bridge")
TEAM = os.environ.get("GOOGLE_TEAM_DIR", "/root/google-team")
CONFIG = os.environ.get("GOOGLE_TEAM_CONFIG", "/etc/google-team.json")
UNIT_DIR = os.environ.get("GOOGLE_UNIT_DIR", "/etc/systemd/system")
SVC = os.environ.get("GOOGLE_UNIT", "google-bridge")
ROOM_CMD = os.environ.get("GOOGLE_ROOM_CMD", "/usr/local/bin/google-room")
RUN_AS = os.environ.get("GOOGLE_USER", "root")
GROK_BRIDGE_SRC = os.environ.get("GOOGLE_GROK_BRIDGE_DIR", "/root/grok-bridge")
GROK_CONFIG_SRC = os.environ.get("GOOGLE_GROK_CONFIG", "/etc/grok-team.json")
HERMES_SRC = os.environ.get("GOOGLE_HERMES_DIR", os.path.join(HOME, ".hermes"))
HERMES_EXPORT_ROOT = os.environ.get("GOOGLE_HERMES_EXPORT", os.path.join(HOME, "hermes-google-src"))
AGY_INSTALL_URL = "https://antigravity.google/cli/install.sh"
CLEANUP_SETUP = "https://raw.githubusercontent.com/rubisvika123-png/ai-victoriarubis/main/scripts/setup-nightly-cleanup.sh"
STARTER = os.environ.get("GOOGLE_STARTER", "https://github.com/rubisvika123-png/ai-victoriarubis.git")

COPY_EXCLUDES = [
    "secrets/", ".git/", "node_modules/", "dashi-plugin-claude-code/",
    "*.env", "*.key", "*.pem", "state/telegram/", "venv/", ".venv/", "__pycache__/", "backups/",
]

MEDIUM_ROLE_HINTS = (
    "assist", "anya", "kurator", "curator", "olya", "helper", "pomosh",
    "secretar", "sekretar", "admin", "sales", "zayavki", "avito", "analyst",
    "trainer", "web", "support",
)

ROLE_TEXT = {
    "techspec": "Ты технический специалист владельца: держишь сервер, агентов и подключения в порядке, чинишь сбои, ставишь новое.",
    "marketer": "Ты маркетолог владельца: пишешь посты и сценарии рилс в его стиле, ведёшь соцсети и контент-план.",
    "assistant": "Ты личный ассистент владельца: дела, напоминания, встречи, почта, поиск.",
}

UNIT_TEMPLATE = """[Unit]
Description=Telegram <-> Google Antigravity bridge for %i
After=network-online.target

[Service]
User={user}
WorkingDirectory={bridge}
Environment=HOME={home}
Environment=PATH={home}/.local/bin:/usr/local/bin:/usr/bin:/bin
Environment=SSH_CONNECTION=1
Environment=AGY_BIN={agy_bin}
Environment=GROK_BRIDGE_DIR={bridge}
ExecStart=/usr/bin/python3 {bridge}/grok_bridge.py {bridge}/%i.env
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""

LIMIT_UNIT = """[Unit]
Description=Google Gemini (Antigravity) 80%% usage warning

[Service]
Type=oneshot
Environment=HOME={home}
Environment=SSH_CONNECTION=1
Environment=AGY_BIN={agy_bin}
Environment=GOOGLE_BRIDGE_DIR={bridge}
Environment=GOOGLE_TEAM_CONFIG={config}
ExecStart=/usr/bin/python3 {bridge}/limit-warn-google.py
"""

LIMIT_TIMER = """[Unit]
Description=Check Google Gemini usage every 30 minutes

[Timer]
OnBootSec=5min
OnUnitActiveSec=30min
Unit=limit-warn-google.service

[Install]
WantedBy=timers.target
"""

CMD = os.path.basename(sys.argv[0]) if sys.argv and sys.argv[0].endswith(".py") else "to-google.py"
FRESH = False
SKIP_SYSTEMD = bool(os.environ.get("GOOGLE_SKIP_SYSTEMD"))
SKIP_LOGIN_CHECK = bool(os.environ.get("GOOGLE_SKIP_LOGIN_CHECK"))
SKIP_SERVER_CHORES = bool(os.environ.get("GOOGLE_SKIP_SERVER_CHORES"))
SKIP_BRIDGE_SELF_TEST = bool(os.environ.get("GOOGLE_SKIP_BRIDGE_SELF_TEST"))


def say(text):
    if not FRESH:
        print(text)


def resolve_agy_bin(override=None):
    for p in (
        override or os.environ.get("AGY_BIN", ""),
        os.path.join(HOME, ".local/bin/agy"),
        "/usr/local/bin/agy",
        "/opt/agy-test/agy",
        shutil.which("agy") or "",
    ):
        if p and os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return os.path.join(HOME, ".local/bin/agy")


def c2g():
    spec = importlib.util.spec_from_file_location("c2g", os.path.join(KIT, "claude-to-gpt.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def sh(cmd, **kw):
    env = dict(
        os.environ,
        HOME=HOME,
        SSH_CONNECTION="1",
        PATH=f"{HOME}/.local/bin:/usr/local/bin:" + os.environ.get("PATH", ""),
    )
    kw.setdefault("env", env)
    return subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True, **kw)


def load_cfg():
    if os.path.isfile(CONFIG):
        return json.load(open(CONFIG, encoding="utf-8"))
    return {
        "user": RUN_AS,
        "team": TEAM,
        "owner": "ВЛАДЕЛЬЦА",
        "rules_file": "AGENTS.md",
        "shared": [],
        "agents": {},
    }


def save_cfg(cfg):
    cfg.setdefault("rules_file", "AGENTS.md")
    os.makedirs(os.path.dirname(CONFIG) or ".", exist_ok=True)
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CONFIG)


def read_env_file(path):
    out = {}
    if not os.path.isfile(path):
        return out
    for line in open(path, encoding="utf-8", errors="ignore"):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                v = v[1:-1]
            out[k.strip()] = v.strip()
    return out


def model_for_role(name, explicit=None):
    """Choose Gemini 4 Neon effort by agent role: high for techspec/marketer/strategist, medium for assistant/curator."""
    if explicit:
        return explicit
    low = (name or "").lower()
    if any(h in low for h in MEDIUM_ROLE_HINTS):
        return "gemini-4-neon-medium"
    return "gemini-4-neon-high"


def convert_mcp_server(entry):
    """Convert a Claude/Cursor MCP server config into Antigravity `~/.gemini/config/mcp_config.json` format."""
    if not isinstance(entry, dict):
        return None
    out = {}
    if "serverUrl" in entry or "url" in entry:
        out["serverUrl"] = entry.get("serverUrl") or entry.get("url")
        if isinstance(entry.get("headers"), dict):
            out["headers"] = dict(entry["headers"])
        out["disabled"] = bool(entry.get("disabled", False))
        return out
    if "command" in entry:
        out["command"] = entry["command"]
        if isinstance(entry.get("args"), list):
            out["args"] = list(entry["args"])
        if isinstance(entry.get("env"), dict):
            out["env"] = dict(entry["env"])
        out["disabled"] = bool(entry.get("disabled", False))
        return out
    return None


def load_mcp_config(path):
    """Read `~/.gemini/config/mcp_config.json`, tolerating the 0-byte file `agy` creates on first run."""
    if not os.path.isfile(path):
        return {}
    raw = open(path, encoding="utf-8").read().strip()
    return json.loads(raw) if raw else {}


GLOBAL_GEMINI_SCHEDULE_RULE = (
    "# ЗАПРЕТ НА ВСТРОЕННЫЙ ИНСТРУМЕНТ `schedule` (техправило моста Antigravity)\n\n"
    "- **Никогда не вызывай встроенный инструмент `schedule`** (ни таймеры `DurationSeconds`, ни `CronExpression`): "
    "в режиме моста `agy acp` активный таймер не даёт ходу завершиться, процесс висит до 30-минутного таймаута и "
    "обрывается мостом — отложенная задача при этом всё равно не выполнится.\n"
    "- Для напоминаний используй `remind.py add`, для расписаний — `tasks.py schedule add`, "
    "для системных задач — `cron` или `at`.\n"
)


def ensure_global_gemini_rules(home=None):
    """Ensure `<home>/.gemini/config/GEMINI.md` carries the global `schedule` ban (loaded on every agy session)."""
    home = home or HOME
    path = os.path.join(home, ".gemini", "config", "GEMINI.md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    existing = open(path, encoding="utf-8").read() if os.path.isfile(path) else ""
    if "ЗАПРЕТ НА ВСТРОЕННЫЙ ИНСТРУМЕНТ `schedule`" in existing:
        return False
    body = (existing.rstrip() + "\n\n" if existing.strip() else "") + GLOBAL_GEMINI_SCHEDULE_RULE
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)
    return True


def claude_oauth_token(server_name, home=None):
    """Read an OAuth accessToken saved by Claude Code in `<home>/.claude/.credentials.json` (e.g. ChatPlace)."""
    home = home or HOME
    path = os.path.join(home, ".claude", ".credentials.json")
    if not os.path.isfile(path):
        return ""
    try:
        oauth = json.load(open(path, encoding="utf-8")).get("mcpOAuth") or {}
    except (OSError, ValueError, AttributeError):
        return ""
    prefix = f"{server_name}|"
    for k, v in oauth.items():
        if k.startswith(prefix) and isinstance(v, dict) and v.get("accessToken"):
            return str(v["accessToken"]).strip()
    return ""


def merge_mcp_into_gemini(servers, home=None):
    """Merge discovered MCP servers into `<home>/.gemini/config/mcp_config.json` (0600), preserving existing entries."""
    home = home or HOME
    clean = {}
    for srv_name, cfg in (servers or {}).items():
        if srv_name == "dashi-channel":
            continue
        conv = convert_mcp_server(cfg)
        if conv:
            if conv.get("serverUrl") and not (conv.get("headers") or {}).get("Authorization"):
                tok = claude_oauth_token(srv_name, home)
                if tok:
                    conv.setdefault("headers", {})["Authorization"] = f"Bearer {tok}"
            clean[srv_name] = conv
    if not clean:
        return []
    path = os.path.join(home, ".gemini", "config", "mcp_config.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = load_mcp_config(path)
    existing = data.setdefault("mcpServers", {})
    added = []
    for k, v in clean.items():
        if k not in existing:
            existing[k] = v
            added.append(k)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(path, 0o600)
    return added


def read_cursor_mcp(home=None):
    home = home or HOME
    path = os.path.join(home, ".cursor", "mcp.json")
    if not os.path.isfile(path):
        return {}
    try:
        return json.load(open(path, encoding="utf-8")).get("mcpServers", {}) or {}
    except (OSError, ValueError):
        return {}


def ram_gb(meminfo="/proc/meminfo"):
    for row in open(meminfo):
        if row.startswith("MemTotal:"):
            return int(row.split()[1]) / 1024 / 1024
    return 0.0


def too_small_msg(meminfo="/proc/meminfo"):
    gb = ram_gb(meminfo)
    if gb >= 3.0:
        return None
    return (
        f"ОШИБКА: у этого сервера {gb:.1f} ГБ памяти, агентам на Google Antigravity нужно 4 ГБ.\n"
        "Скорее всего, это маленький сервер под VPN. Возьмите сервер для агентов (2 core CPU, 4 Gb RAM)."
    )


def clean_new_args(args):
    text = unicodedata.normalize("NFKC", " ".join(args))
    text = re.sub(r"[\u200b-\u200d\u2060\ufeff]", "", text)
    text = re.sub(r"[\u2010-\u2015\u2212]", "-", text)
    parts = [re.sub(r"(?i)^id:?", "", p) for p in text.split()]
    parts = [p for p in parts if p]
    if len(parts) < 3:
        if len(parts) == 2 and re.fullmatch(r"\d{6,12}:\S+", parts[1]):
            return parts, "ОШИБКА: не вижу ваш ID. Между токеном и ID должен быть пробел."
        return parts, "ОШИБКА: не хватает частей. Нужно через пробел: имя агента, токен бота, ваш ID."
    if len(parts) > 4:
        return parts, "ОШИБКА: лишние слова в команде. Нужно только: имя агента, токен бота, ваш ID."
    if not re.fullmatch(r"[a-z0-9]+", parts[0]):
        return parts, "ОШИБКА: имя агента — латиницей маленькими буквами, например techspec."
    if not re.fullmatch(r"\d{6,12}:[A-Za-z0-9_-]{30,}", parts[1]):
        return parts, "ОШИБКА: токен бота не похож на токен от BotFather — скопируйте его заново."
    if not parts[2].isdigit():
        return parts, "ОШИБКА: ID — только цифры (из @userinfobot)."
    return parts, None


def parse_when(when):
    m = re.fullmatch(r"\s*(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d(?::\d\d)?)\s*(?:([+-]\d\d):?(\d\d)|Z)?\s*", when)
    if not m:
        return None
    zone = f"{m.group(3)}:{m.group(4)}" if m.group(3) else ("+00:00" if when.strip().endswith("Z") else "")
    try:
        return dt.datetime.fromisoformat(f"{m.group(1)}T{m.group(2)}{zone}")
    except ValueError:
        return None


def diagnose_agy_error(text):
    low = (text or "").lower()
    if any(k in low for k in ("unsupported", "not available in your country", "region", "restricted", "location")):
        return (
            "Google заблокировал доступ по стране аккаунта (скорее всего, у аккаунта страна Россия). "
            "Проверьте policies.google.com/terms — нужна зарубежная почта (не Россия), прогретая >24 часов."
        )
    if any(k in low for k in ("authentication required", "not logged in", "unauthorized", "sign in", "login")):
        return f"Вход в Google не выполнен — запустите: SSH_CONNECTION=1 {resolve_agy_bin()} login --no-browser"
    return None


def check_agy_login(agy_bin=None):
    exe = resolve_agy_bin(agy_bin)
    if not os.path.isfile(exe):
        return False, f"Antigravity CLI не найден ({exe}) — сначала выполните setup"
    base_env = {k: v for k, v in os.environ.items() if k not in ("SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY")}
    base_env["HOME"] = HOME
    base_env["PATH"] = f"{HOME}/.local/bin:/usr/local/bin:" + os.environ.get("PATH", "")
    last_out = ""
    for env in (dict(base_env, SSH_CONNECTION="1"), base_env):
        r = subprocess.run([exe, "usage"], capture_output=True, text=True, env=env)
        out = (r.stdout + "\n" + r.stderr).strip()
        if "Gemini Models" in out:
            return True, out
        last_out = out
    hint = diagnose_agy_error(last_out)
    return False, hint or f"Вход не подтверждён: {last_out[:250]}"


# --- setup & login --------------------------------------------------------------
def setup():
    msg = too_small_msg()
    if msg:
        sys.exit(msg)
    for tool in ("rsync", "curl", "python3", "git"):
        if not shutil.which(tool):
            sys.exit(f"ОШИБКА: нет программы {tool}: apt install -y {tool}")
    try:
        import yaml  # noqa: F401
    except ImportError:
        print("ставлю python3-yaml…", "ок" if sh("apt-get install -y python3-yaml").returncode == 0 else "НЕ ВЫШЛО")

    agy_bin = resolve_agy_bin()
    if not os.path.isfile(agy_bin):
        print("ставлю Google Antigravity CLI (agy)…")
        r = sh(f"curl -fsSL {AGY_INSTALL_URL} | bash")
        agy_bin = resolve_agy_bin()
        if not os.path.isfile(agy_bin):
            sys.exit("ОШИБКА: Antigravity CLI (agy) не поставился:\n" + r.stdout[-800:] + r.stderr[-800:])

    os.makedirs(BRIDGE, exist_ok=True)
    os.makedirs(TEAM, exist_ok=True)
    for f in ("grok_bridge.py", "remind.py", "tasks.py", "test_grok_bridge.py", "google_mail.py",
              "room_forwarder.py", "grok_room.py"):
        shutil.copy2(os.path.join(KIT, "bridge", f), os.path.join(BRIDGE, f))
    for f in ("grok-sync.py", "claude-to-gpt.py", "to-google.py", "limit-warn-google.py"):
        shutil.copy2(os.path.join(KIT, f), os.path.join(BRIDGE, f))
    shutil.copytree(os.path.join(KIT, "templates"), os.path.join(BRIDGE, "templates"), dirs_exist_ok=True)
    shutil.copy2(os.path.join(KIT, "templates/student/GOOGLE-COMMON.md"), os.path.join(TEAM, "GOOGLE-COMMON.md"))
    ensure_global_gemini_rules(HOME)

    if not (SKIP_BRIDGE_SELF_TEST or os.environ.get("GOOGLE_SKIP_BRIDGE_SELF_TEST")):
        t = sh([sys.executable, os.path.join(BRIDGE, "test_grok_bridge.py")], cwd=BRIDGE)
        if not re.search(r"\nOK( \(skipped=\d+\))?$", t.stderr.rstrip()):
            sys.exit("ОШИБКА: проверки моста не прошли:\n" + t.stderr[-1500:])

    os.makedirs(UNIT_DIR, exist_ok=True)
    with open(os.path.join(UNIT_DIR, f"{SVC}@.service"), "w", encoding="utf-8") as f:
        f.write(UNIT_TEMPLATE.format(bridge=BRIDGE, home=HOME, user=RUN_AS, agy_bin=agy_bin))
    if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
        sh("systemctl daemon-reload")

    try:
        with open(ROOM_CMD, "w", encoding="utf-8") as f:
            f.write(
                f"#!/bin/sh\nexec env GROK_UNIT={SVC} GROK_ROOM_NAME={os.path.basename(ROOM_CMD)} "
                f"GROK_ENGINE_LABEL=Google /usr/bin/python3 {BRIDGE}/grok_room.py \"$@\"\n"
            )
        os.chmod(ROOM_CMD, 0o755)
    except OSError as e:
        print(f"команда {ROOM_CMD} не поставилась ({e}) — запускай: GROK_UNIT={SVC} python3 {BRIDGE}/grok_room.py ИМЯ")

    cfg = load_cfg()
    cfg["rules_file"] = "AGENTS.md"
    for d in sorted(glob.glob(os.path.join(HOME, "*brain*"))):
        if os.path.isdir(d) and not any(s == d for s, _ in cfg["shared"]):
            cfg["shared"].append([d, os.path.join(TEAM, "shared", os.path.basename(d))])
    save_cfg(cfg)

    if HOME != "/root" or SKIP_SERVER_CHORES or os.environ.get("GOOGLE_SKIP_SERVER_CHORES"):
        print("системный cron, ночная чистка и таймер лимита — пропускаю (тест/не-root режим)")
    else:
        cron = sh("crontab -l").stdout
        line = f"17 * * * * GROK_TEAM_CONFIG={CONFIG} /usr/bin/python3 {BRIDGE}/grok-sync.py >> {TEAM}/google-sync.log 2>&1  # google-team"
        if CONFIG not in cron:
            subprocess.run(["crontab", "-"], input=cron.rstrip("\n") + "\n" + line + "\n", text=True)
        if sh("systemctl is-enabled nightly-cleanup.timer").returncode != 0:
            r = sh(f"curl -fsSL {CLEANUP_SETUP} | bash")
            print("ночная чистка сервера в 4:00…", "ок" if r.returncode == 0 else "НЕ ВЫШЛО")
        with open(os.path.join(UNIT_DIR, "limit-warn-google.service"), "w", encoding="utf-8") as f:
            f.write(LIMIT_UNIT.format(home=HOME, agy_bin=agy_bin, bridge=BRIDGE, config=CONFIG))
        with open(os.path.join(UNIT_DIR, "limit-warn-google.timer"), "w", encoding="utf-8") as f:
            f.write(LIMIT_TIMER)
        sh("systemctl daemon-reload")
        sh("systemctl enable --now limit-warn-google.timer")

    print(f"Готово: Antigravity CLI {agy_bin}, мост {BRIDGE}, папка команды {TEAM}, обновление правил раз в час.")
    print(f"Дальше: вход в зарубежный Google-аккаунт (НЕ Россия) — SSH_CONNECTION=1 {agy_bin} login --no-browser")


def login():
    ok, info = check_agy_login()
    if ok:
        print("Google Antigravity: вход уже выполнен ✅")
        for ln in info.splitlines():
            if "Gemini Models" in ln:
                print(" ", ln.strip())
        return 0
    agy_bin = resolve_agy_bin()
    if not os.path.isfile(agy_bin):
        sys.exit(f"ОШИБКА: Antigravity CLI не найден ({agy_bin}) — сначала выполните setup")
    print("Откройте ссылку ниже в браузере под зарубежным Google-аккаунтом (НЕ Россия), подтвердите вход и вставьте код:")
    env = dict(os.environ, HOME=HOME, SSH_CONNECTION="1",
               PATH=f"{HOME}/.local/bin:/usr/local/bin:" + os.environ.get("PATH", ""))
    r = subprocess.run([agy_bin, "login", "--no-browser"], env=env)
    if r.returncode != 0:
        return r.returncode
    ok, info = check_agy_login()
    print("Google Antigravity: вход выполнен ✅\n" + info if ok else "Google Antigravity: НЕ готов — " + info)
    return 0 if ok else 1


# --- discovery across Claude, Grok, and GPT (Hermes) ----------------------------
def normalize_name(raw):
    s = re.sub(r"^ai-", "", (raw or "").strip().lower())
    s = re.sub(r"[^a-z0-9]+", "", s)
    return s or "agent"


def gather_claude(agent_dir, name, explicit_model=None):
    m = c2g()
    agent_dir = os.path.abspath(agent_dir)
    if not os.path.isfile(os.path.join(agent_dir, "CLAUDE.md")):
        sys.exit(f"ОШИБКА: в {agent_dir} нет CLAUDE.md — это не папка агента")
    env = m.read_env(os.path.join(agent_dir, "secrets/channel.env"))
    mem = m.find_memory_dirs(agent_dir, HOME)
    tz = "Asia/Bangkok" if m.owner_tz(agent_dir, mem) == 7 else "Europe/Moscow"
    tz = load_cfg().get("owner_tz") or tz
    mcp = dict(m.find_mcp(agent_dir, HOME))
    mcp.update(read_cursor_mcp(HOME))
    return {
        "source_engine": "claude",
        "source_unit": "",
        "m": m,
        "agent_dir": agent_dir,
        "name": name,
        "copy": os.path.join(TEAM, name),
        "token": env.get("TELEGRAM_BOT_TOKEN", ""),
        "allowed": m.allowed_ids(agent_dir, env),
        "groq": env.get("GROQ_API_KEY", ""),
        "kie": env.get("KIE_API_KEY", ""),
        "group_chats": "",
        "bot_username": "",
        "turn_timeout": "",
        "video_as_document": "",
        "model": model_for_role(name, explicit_model),
        "memory": mem,
        "tz": tz,
        "skills": m.skill_dirs(agent_dir, HOME),
        "mcp": mcp,
        "schedules": m.find_schedules(agent_dir),
        "manual": m.find_manual_schedules(agent_dir),
        "rooms": sorted(m.agent_rooms(agent_dir)),
        "grok_state_dir": "",
    }


def gather_grok_env(env_path, explicit_model=None):
    m = c2g()
    name = os.path.splitext(os.path.basename(env_path))[0]
    env = read_env_file(env_path)
    grok_cfg = json.load(open(GROK_CONFIG_SRC, encoding="utf-8")) if os.path.isfile(GROK_CONFIG_SRC) else {}
    agent_cfg = grok_cfg.get("agents", {}).get(name, {})
    agent_dir = agent_cfg.get("live") or env.get("AGENT_DIR", "")
    if not agent_dir or not os.path.isdir(agent_dir):
        return None
    copy_src = env.get("AGENT_DIR", "")
    mem = list(agent_cfg.get("memory", []))
    if copy_src and os.path.isdir(os.path.join(copy_src, "agent-memory")):
        mem.append(os.path.join(copy_src, "agent-memory"))
    for d in m.find_memory_dirs(agent_dir, HOME):
        if d not in mem:
            mem.append(d)
    tz = load_cfg().get("owner_tz") or grok_cfg.get("owner_tz") or "Europe/Moscow"
    allowed = [x.strip() for x in env.get("ALLOWED_CHAT", "").split(",") if x.strip()]
    mcp = read_cursor_mcp(HOME)
    if os.path.isdir(agent_dir):
        mcp.update(m.find_mcp(agent_dir, HOME))
    old_model = env.get("MODEL", "")
    if explicit_model:
        model = explicit_model
    elif old_model.endswith("-medium"):
        model = "gemini-4-neon-medium"
    elif old_model.endswith("-high"):
        model = "gemini-4-neon-high"
    else:
        model = model_for_role(name)
    return {
        "source_engine": "grok",
        "source_unit": f"grok-bridge@{name}.service",
        "m": m,
        "agent_dir": os.path.abspath(agent_dir),
        "grok_copy": os.path.abspath(copy_src) if copy_src and os.path.isdir(copy_src) else "",
        "name": name,
        "copy": os.path.join(TEAM, name),
        "token": env.get("TELEGRAM_BOT_TOKEN", ""),
        "allowed": allowed,
        "groq": env.get("GROQ_API_KEY", ""),
        "kie": env.get("KIE_API_KEY", ""),
        "group_chats": env.get("GROUP_CHATS", ""),
        "bot_username": env.get("BOT_USERNAME", ""),
        "turn_timeout": env.get("TURN_TIMEOUT", ""),
        "video_as_document": env.get("VIDEO_AS_DOCUMENT", ""),
        "model": model,
        "memory": [d for d in mem if os.path.isdir(d)],
        "tz": tz,
        "skills": m.skill_dirs(copy_src or agent_dir, HOME),
        "mcp": mcp,
        "schedules": [],
        "manual": [],
        "rooms": list(agent_cfg.get("rooms", [])),
        "grok_state_dir": env.get("STATE_DIR", ""),
    }


def gather_hermes_profile(profile_name, pdir, explicit_model=None):
    env = read_env_file(os.path.join(pdir, ".env"))
    token = env.get("TELEGRAM_BOT_TOKEN", "")
    if not token:
        return None
    name_map = {"default": "techspec", "ai-assistant": "assistant", "ai-marketing": "marketer", "ai-video": "editor"}
    name = name_map.get(profile_name, normalize_name(profile_name))
    allowed = [
        x.strip()
        for x in (env.get("TELEGRAM_ALLOWED_USERS") or env.get("TELEGRAM_HOME_CHANNEL") or "").split(",")
        if x.strip()
    ]
    export_dir = os.path.join(HERMES_EXPORT_ROOT, name)
    os.makedirs(export_dir, exist_ok=True)
    soul = os.path.join(pdir, "SOUL.md")
    if os.path.isfile(soul):
        shutil.copy2(soul, os.path.join(export_dir, "CLAUDE.md"))
    mem = []
    for sub in ("memories", "knowledge"):
        d = os.path.join(pdir, sub)
        if os.path.isdir(d):
            mem.append(d)
    skills = [os.path.join(pdir, "skills")] if os.path.isdir(os.path.join(pdir, "skills")) else []
    tz = load_cfg().get("owner_tz") or "Europe/Moscow"
    unit = "hermes-gateway.service" if profile_name == "default" else f"hermes-gateway-{profile_name}.service"
    return {
        "source_engine": "hermes",
        "source_unit": unit,
        "m": c2g(),
        "agent_dir": os.path.abspath(export_dir),
        "name": name,
        "copy": os.path.join(TEAM, name),
        "token": token,
        "allowed": allowed,
        "groq": env.get("GROQ_API_KEY", ""),
        "kie": env.get("KIE_API_KEY", ""),
        "group_chats": "",
        "bot_username": "",
        "turn_timeout": "",
        "video_as_document": "",
        "model": model_for_role(name, explicit_model),
        "memory": mem,
        "tz": tz,
        "skills": skills,
        "mcp": read_cursor_mcp(HOME),
        "schedules": [],
        "manual": [],
        "rooms": [],
        "grok_state_dir": "",
    }


def discover_all(explicit_model=None):
    """Find every agent on the server across Grok, Claude, and GPT/Hermes (deduped by bot token)."""
    found = []
    seen_tokens = set()
    seen_names = set()

    # 1. Grok team (takes precedence over frozen Claude source folders for the same bot token)
    if os.path.isdir(GROK_BRIDGE_SRC):
        for ep in sorted(glob.glob(os.path.join(GROK_BRIDGE_SRC, "*.env"))):
            p = gather_grok_env(ep, explicit_model)
            if p and p["token"] and p["token"] not in seen_tokens:
                seen_tokens.add(p["token"])
                seen_names.add(p["name"])
                found.append(p)

    # 2. Claude agents (~/ai-*)
    for d in sorted(glob.glob(os.path.join(HOME, "ai-*"))):
        if not os.path.isdir(d) or not os.path.isfile(os.path.join(d, "CLAUDE.md")):
            continue
        if not os.path.isfile(os.path.join(d, "secrets", "channel.env")):
            continue
        base = os.path.basename(d)
        name = "techspec" if base == "ai-victoriarubis" else normalize_name(base)
        p = gather_claude(d, name, explicit_model)
        if p["token"] and p["token"] in seen_tokens:
            continue
        if name in seen_names:
            name = normalize_name(base + "2")
            p["name"] = name
            p["copy"] = os.path.join(TEAM, name)
        if p["token"]:
            seen_tokens.add(p["token"])
        seen_names.add(p["name"])
        found.append(p)

    # 3. GPT / Hermes profiles
    if os.path.isdir(HERMES_SRC):
        candidates = []
        if os.path.isfile(os.path.join(HERMES_SRC, "SOUL.md")):
            candidates.append(("default", HERMES_SRC))
        for d in sorted(glob.glob(os.path.join(HERMES_SRC, "profiles", "*"))):
            if os.path.isfile(os.path.join(d, "SOUL.md")):
                candidates.append((os.path.basename(d), d))
        for pname, pdir in candidates:
            p = gather_hermes_profile(pname, pdir, explicit_model)
            if p and p["token"] and p["token"] not in seen_tokens:
                seen_tokens.add(p["token"])
                seen_names.add(p["name"])
                found.append(p)

    return found


def show(p):
    if FRESH:
        print(f"Агент «{p['name']}»: модель {p['model']}, бот {'есть' if p['token'] else 'НЕТ'}, "
              f"отвечает: {', '.join(p['allowed']) or 'НИКОМУ'}, часовой пояс: {p['tz']}")
        return [] if p["token"] and p["allowed"] else ["нет токена бота или ID владельца"]
    print(f"Агент «{p['name']}» ({p['source_engine']} → Google Antigravity, модель {p['model']})")
    print(f"  исходник: {p['agent_dir']} → {p['copy']}")
    print(f"  бот: {'есть' if p['token'] else 'НЕТ'}; отвечает: {', '.join(p['allowed']) or 'НИКОМУ'}; "
          f"голосовые: {'есть' if p['groq'] else 'нет ключа Groq'}; пояс: {p['tz']}")
    print(f"  память: {', '.join(p['memory']) or 'нет'}")
    print(f"  навыки: {', '.join(p['skills']) or 'нет'}; MCP: {', '.join(p['mcp']) or 'нет'}")
    problems = []
    if not p["token"]:
        problems.append(f"{p['name']}: нет TELEGRAM_BOT_TOKEN")
    if not p["allowed"]:
        problems.append(f"{p['name']}: не нашёл ID владельца")
    return problems


def fill(tpl, **kw):
    text = open(os.path.join(KIT, "templates/student", tpl), encoding="utf-8").read()
    for k, v in kw.items():
        text = text.replace("{" + k + "}", v)
    return text


def apply(p):
    m, name, copy = p["m"], p["name"], p["copy"]
    os.makedirs(copy, exist_ok=True)
    os.makedirs(BRIDGE, exist_ok=True)
    os.makedirs(TEAM, exist_ok=True)
    if not os.path.isfile(os.path.join(TEAM, "GOOGLE-COMMON.md")):
        shutil.copy2(os.path.join(KIT, "templates/student/GOOGLE-COMMON.md"), os.path.join(TEAM, "GOOGLE-COMMON.md"))
    ensure_global_gemini_rules(HOME)

    ex = sum((["--exclude", e] for e in COPY_EXCLUDES), [])
    src_copy = p.get("grok_copy") or p["agent_dir"]
    subprocess.run(["rsync", "-a", *ex, src_copy + "/", copy + "/"], check=True)

    for sd in p["skills"]:
        if os.path.isdir(sd) and not os.path.realpath(sd).startswith(os.path.realpath(src_copy) + os.sep):
            dst = os.path.join(copy, "skills-shared", re.sub(r"[^A-Za-z0-9]+", "-", sd).strip("-"))
            subprocess.run(["rsync", "-a", "--exclude", "everything-claude-code/", sd + "/", dst + "/"],
                           check=False, capture_output=True)

    # Export Claude dialog history if moving from Claude
    dialog = os.path.join(copy, "state", "claude-dialog.md")
    n = 0
    if p["source_engine"] == "claude":
        n = m.export_claude_dialog(p["agent_dir"], HOME, dialog)
    hist = ""
    if n:
        hist = (
            f"\n## Моя работа до переезда (не начинаю с чистого листа)\n"
            f"Вся прежняя переписка с владельцем — {dialog} (по датам, старые сверху). "
            f"Если владелец ссылается на прошлое — сначала `grep -n -i '<слово>' {dialog}`."
        )

    cfg = load_cfg()
    for d in sorted(glob.glob(os.path.join(HOME, "*brain*"))):
        if os.path.isdir(d) and not any(s == d for s, _ in cfg.setdefault("shared", [])):
            cfg["shared"].append([d, os.path.join(TEAM, "shared", os.path.basename(d))])
    cfg["agents"][name] = {
        "live": p["agent_dir"],
        "memory": p["memory"],
        "source_engine": p["source_engine"],
        "source_unit": p.get("source_unit", ""),
        "rooms": p.get("rooms", []),
    }
    save_cfg(cfg)

    team_list = ", ".join(sorted(cfg["agents"]))
    agy_bin = resolve_agy_bin()
    with open(os.path.join(copy, "GOOGLE.md"), "w", encoding="utf-8") as f:
        f.write(fill(
            "GOOGLE.md.tpl",
            DATE=dt.date.today().strftime("%d.%m.%Y"),
            COPY=copy,
            TZ=p["tz"],
            NAME=name,
            LIVE=p["agent_dir"],
            KIT=KIT,
            BRIDGE=BRIDGE,
            CONFIG=CONFIG,
            HOME=HOME,
            AGY_BIN=agy_bin,
            HISTORY=hist,
        ))
    # Drop stale GROK.md from Grok copy so grok-sync uses GOOGLE.md cleanly
    stale_grok = os.path.join(copy, "GROK.md")
    if os.path.isfile(stale_grok):
        os.remove(stale_grok)

    for other in cfg["agents"]:
        od = os.path.join(cfg["team"], other, "grok-overrides")
        os.makedirs(od, exist_ok=True)
        with open(os.path.join(od, "02-handoff.md"), "w", encoding="utf-8") as f:
            f.write(fill("02-handoff.md.tpl", TEAM_LIST=team_list, BRIDGE=BRIDGE, NAME=other, TZ=p["tz"]))

    added_mcp = merge_mcp_into_gemini(p["mcp"], HOME)

    state = os.path.join(BRIDGE, f"state-{name}")
    os.makedirs(state, exist_ok=True)
    # Carry over Grok bridge reminders & schedules if migrating from Grok
    grok_state = p.get("grok_state_dir", "")
    if grok_state and os.path.isdir(grok_state):
        for fname in ("reminders.jsonl", "schedules.jsonl", "reminders.json", "schedules.json", "seen-groups.json"):
            sp = os.path.join(grok_state, fname)
            dp = os.path.join(state, fname)
            if os.path.isfile(sp) and not os.path.isfile(dp):
                shutil.copy2(sp, dp)
    # Always start with a clean session.txt on the new agy engine
    sess = os.path.join(state, "session.txt")
    if os.path.isfile(sess):
        os.remove(sess)

    env_path = os.path.join(BRIDGE, f"{name}.env")
    if not p["groq"] and os.path.isfile(env_path):
        p["groq"] = read_env_file(env_path).get("GROQ_API_KEY", "")
    allowed = ",".join(p["allowed"])
    env_lines = [
        f"TELEGRAM_BOT_TOKEN={p['token']}",
        f"ALLOWED_CHAT={allowed}",
        f"AGENT_DIR={copy}",
        "BACKEND=agy",
        f"AGY_BIN={agy_bin}",
        f"MODEL={p['model']}",
        f"GROQ_API_KEY={p['groq']}",
        f"STATE_DIR={state}",
        'OWNER_FORMS="владелец|владельца|владельцу"',
    ]
    if p.get("kie"):
        env_lines.append(f"KIE_API_KEY={p['kie']}")
    if p.get("group_chats"):
        env_lines.append(f"GROUP_CHATS={p['group_chats']}")
    if p.get("bot_username"):
        env_lines.append(f"BOT_USERNAME={p['bot_username']}")
    if p.get("turn_timeout"):
        env_lines.append(f"TURN_TIMEOUT={p['turn_timeout']}")
    if p.get("video_as_document"):
        env_lines.append(f"VIDEO_AS_DOCUMENT={p['video_as_document']}")
    with open(env_path, "w", encoding="utf-8") as f:
        f.write("\n".join(env_lines) + "\n")
    os.chmod(env_path, 0o600)

    # Migrate Claude cron schedules (when no room forwarder) and future reminders
    tasks_py = os.path.join(BRIDGE, "tasks.py") if os.path.isfile(os.path.join(BRIDGE, "tasks.py")) else os.path.join(KIT, "bridge", "tasks.py")
    remind_py = os.path.join(BRIDGE, "remind.py") if os.path.isfile(os.path.join(BRIDGE, "remind.py")) else os.path.join(KIT, "bridge", "remind.py")
    if p["schedules"] and not p.get("rooms"):
        have = sh([sys.executable, tasks_py, "schedule", "list", "--agent", name],
                  env=dict(os.environ, GROK_BRIDGE_DIR=BRIDGE)).stdout
        for sched, text in p["schedules"]:
            if text[:60] not in have:
                sh([sys.executable, tasks_py, "schedule", "add", "--agent", name,
                    "--cron", sched, "--tz", m.server_tz(), "--text", text],
                   env=dict(os.environ, GROK_BRIDGE_DIR=BRIDGE))

    moved = 0
    now = dt.datetime.now(dt.timezone.utc)
    for path in glob.glob(os.path.join(p["agent_dir"], "**/reminders.tsv"), recursive=True):
        for line in open(path, encoding="utf-8", errors="ignore"):
            if "\t" not in line:
                continue
            when, text = line.rstrip("\n").split("\t", 1)
            t = parse_when(when)
            if t is None:
                continue
            t = (t if t.tzinfo else t.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc)
            if t > now:
                loc = t.astimezone(ZoneInfo(p["tz"]))
                sh([sys.executable, remind_py, "add", "--agent", name,
                    "--at", loc.strftime("%Y-%m-%d %H:%M"), "--tz", p["tz"], "--text", text],
                   env=dict(os.environ, GROK_BRIDGE_DIR=BRIDGE))
                moved += 1

    sync_py = os.path.join(BRIDGE, "grok-sync.py") if os.path.isfile(os.path.join(BRIDGE, "grok-sync.py")) else os.path.join(KIT, "grok-sync.py")
    r = sh([sys.executable, sync_py, "--config", CONFIG])
    if r.returncode:
        sys.exit("ОШИБКА сборки правил AGENTS.md:\n" + r.stderr[-1500:])
    say(r.stdout.strip())
    say(f"Собран: {copy} (модель {p['model']}). Напоминаний перенесено: {moved}. Новых MCP: {', '.join(added_mcp) or 'нет'}.")
    say(f"Прежний агент ещё работает. Переключить на Google: {CMD} switch {name}")


# --- switch / back / check ------------------------------------------------------
def claude_units(agent_dir):
    out = []
    for uf in glob.glob(os.path.join(UNIT_DIR, "*.service")):
        try:
            text = open(uf, encoding="utf-8", errors="ignore").read()
        except OSError:
            continue
        wd = re.search(r"^WorkingDirectory=(\S+)", text, re.M)
        if wd and os.path.realpath(wd.group(1)) == os.path.realpath(agent_dir) and SVC not in uf:
            out.append(os.path.basename(uf))
    return out


def watchdog_toggle(agent_dir, off=True):
    changed = []
    agent = os.path.realpath(agent_dir)
    for uf in sorted(glob.glob(os.path.join(UNIT_DIR, "agent-watchdog*.service"))):
        mm = re.search(r"^ExecStart=.*?(/\S*watchdog\S*\.sh)", open(uf, encoding="utf-8").read(), re.M)
        if not mm or not os.path.isfile(mm.group(1)):
            continue
        wd = mm.group(1)
        s = open(wd, encoding="utf-8").read()
        if off:
            new = re.sub(
                r'^(\s*)\[([^\]]+)\]="([^"]+)"',
                lambda x: (f'{x.group(1)}# [{x.group(2)}]="{x.group(3)}"  # на Google'
                           if os.path.realpath(x.group(3)) == agent else x.group(0)),
                s,
                flags=re.M,
            )
        else:
            new = re.sub(r'^(\s*)# \[([^\]]+)\]="([^"]+)"  # на Google', r'\1[\2]="\3"', s, flags=re.M)
        if new != s:
            shutil.copy2(wd, wd + ".bak-to-google")
            with open(wd, "w", encoding="utf-8") as f:
                f.write(new)
            if sh(["bash", "-n", wd]).returncode:
                shutil.copy2(wd + ".bak-to-google", wd)
                continue
            if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
                sh(["systemctl", "restart", os.path.basename(uf)])
            changed.append(wd)
    return changed


def switch(name):
    cfg = load_cfg()
    if name not in cfg["agents"]:
        sys.exit(f"ОШИБКА: агента {name} нет — сначала apply")
    if not (SKIP_LOGIN_CHECK or os.environ.get("GOOGLE_SKIP_LOGIN_CHECK")):
        ok, info = check_agy_login()
        if not ok:
            sys.exit("ОШИБКА входа Google Antigravity: " + info)

    a = cfg["agents"][name]
    agent_dir = a["live"]
    src = a.get("source_engine", "claude")
    stopped = []

    if src == "grok":
        unit = a.get("source_unit") or f"grok-bridge@{name}.service"
        if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
            sh(["systemctl", "disable", "--now", unit])
        stopped.append(unit)
        # Also stop old Cursor/Grok limit-warn.timer so it does not spam errors after Grok is cancelled.
        if os.path.isfile(os.path.join(UNIT_DIR, "limit-warn.timer")):
            if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
                sh(["systemctl", "disable", "--now", "limit-warn.timer"])
            stopped.append("limit-warn.timer")
    elif src == "hermes":
        unit = a.get("source_unit") or "hermes-gateway.service"
        if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
            sh(["systemctl", "--user", "disable", "--now", unit])
            sh(["systemctl", "disable", "--now", unit])
        stopped.append(unit)
    else:
        watchdog_toggle(agent_dir, off=True)
        for u in claude_units(agent_dir):
            if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
                sh(["systemctl", "disable", "--now", u])
            stopped.append(u)
        for room in sorted(c2g().agent_rooms(agent_dir)):
            if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
                sh(["tmux", "kill-session", "-t", room])

    a["stopped_units"] = stopped
    save_cfg(cfg)

    if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
        r = sh(["systemctl", "enable", "--now", f"{SVC}@{name}"])
        if r.returncode != 0:
            sys.exit("ОШИБКА запуска моста на Google:\n" + r.stderr)
        for room in a.get("rooms", []):
            sh(["tmux", "new-session", "-d", "-s", room,
                f"GROK_BRIDGE_DIR={BRIDGE} python3 {os.path.join(BRIDGE, 'room_forwarder.py')} {name}"])
    print(f"Агент «{name}» переключён на Google Antigravity (прежние остановлены: {', '.join(stopped) or 'нет'}).")


def back(name):
    cfg = load_cfg()
    if name not in cfg["agents"]:
        sys.exit(f"ОШИБКА: агента {name} нет в {CONFIG}")
    a = cfg["agents"][name]
    agent_dir = a["live"]
    src = a.get("source_engine", "claude")

    if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
        sh(["systemctl", "disable", "--now", f"{SVC}@{name}"])
        for room in a.get("rooms", []):
            sh(["tmux", "kill-session", "-t", room])

    restored = list(a.get("stopped_units") or [])
    if src == "grok":
        units = restored or [a.get("source_unit") or f"grok-bridge@{name}.service"]
        if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
            for u in units:
                sh(["systemctl", "enable", "--now", u])
    elif src == "hermes":
        units = restored or [a.get("source_unit") or "hermes-gateway.service"]
        if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
            for u in units:
                sh(["systemctl", "--user", "enable", "--now", u])
    else:
        watchdog_toggle(agent_dir, off=False)
        units = restored or claude_units(agent_dir)
        if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
            for u in units:
                sh(["systemctl", "enable", "--now", u])
    print(f"Откат «{name}»: Google выключен, возвращено ({src}): {', '.join(units) or 'запустите как было'}.")


def check(name):
    cfg = load_cfg()
    copy = os.path.join(cfg["team"], name)
    env = read_env_file(os.path.join(BRIDGE, f"{name}.env"))
    ok = True

    def line(good, text):
        nonlocal ok
        ok = ok and bool(good)
        print(("ок   " if good else "НЕТ  ") + text)

    try:
        me = json.load(urllib.request.urlopen(
            f"https://api.telegram.org/bot{env.get('TELEGRAM_BOT_TOKEN', '')}/getMe", timeout=20))
        line(me.get("ok"), f"бот @{me['result']['username']} отвечает Телеграму")
    except Exception as e:
        line(False, f"бот: {type(e).__name__}")

    line(sh(["systemctl", "is-active", f"{SVC}@{name}"]).stdout.strip() == "active", "мост Google работает")
    login_ok, login_info = check_agy_login()
    line(login_ok, "Google Antigravity: вход и подписка активны" if login_ok else login_info)

    path = os.path.join(copy, "AGENTS.md")
    rules = open(path, encoding="utf-8").read() if os.path.isfile(path) else ""
    for must, what in (
        ("## Как я работаю", "общий порядок работы"),
        ("## Я на Google (Antigravity", "правила моста Antigravity"),
        ("ЗАПРЕТ НА ВСТРОЕННЫЙ ИНСТРУМЕНТ `schedule`", "запрет встроенного schedule"),
        ("tasks.py handoff", "передача задач"),
        ("remind.py add", "напоминания"),
    ):
        line(must in rules, f"в AGENTS.md: {what}")

    agy_bin = resolve_agy_bin()
    r = sh(f"cd {copy} && timeout 180 {agy_bin} --model {env.get('MODEL', 'gemini-4-neon-medium')} "
           "-p 'Служебная проверка: ответь одним словом — готов'")
    line("готов" in (r.stdout or "").lower(),
         f"Antigravity отвечает в папке агента ({(r.stdout or r.stderr).strip()[:80]})")
    say("ПРОВЕРКА ПРОЙДЕНА ✅" if ok else "ЕСТЬ ОШИБКИ — исправить строки «НЕТ»")
    return ok


# --- new agent from scratch & service connectors --------------------------------
def new_agent(name, token, owner, persona=None, base=None):
    base = base or HOME
    agent_dir = os.path.join(base, f"ai-{name}")
    if not os.path.isdir(agent_dir):
        r = sh(["git", "clone", "-q", STARTER, agent_dir])
        if r.returncode:
            sys.exit("ОШИБКА: не скачал стартовую папку агента:\n" + r.stderr[-500:])
    os.makedirs(os.path.join(agent_dir, "secrets"), exist_ok=True)
    env = os.path.join(agent_dir, "secrets", "channel.env")
    with open(env, "w", encoding="utf-8") as f:
        f.write(f"TELEGRAM_BOT_TOKEN={token}\nTELEGRAM_ALLOWED_USER_IDS={owner}\nAGENT_ID={name}\n")
    os.chmod(env, 0o600)
    cfgp = os.path.join(agent_dir, "dashi-plugin-claude-code/plugin/state/telegram/config.json")
    os.makedirs(os.path.dirname(cfgp), exist_ok=True)
    with open(cfgp, "w", encoding="utf-8") as f:
        json.dump({"allowed_chat_ids": [int(owner)]}, f)
    claude_md = os.path.join(agent_dir, "CLAUDE.md")
    text = open(claude_md, encoding="utf-8").read()
    if "{{ИМЯ_АГЕНТА}}" in text:
        text = (
            text.replace("{{ИМЯ_АГЕНТА}}", persona or {"techspec": "Техспец", "marketer": "Маркетолог",
                                                        "assistant": "Ассистент"}.get(name, name))
                .replace("{{КАК_ОБРАЩАТЬСЯ}}", "по имени, когда владелец его назовёт")
                .replace("{{...}}", "")
        )
        if name in ROLE_TEXT and "## Моя роль" not in text:
            text += f"\n\n## Моя роль\n{ROLE_TEXT[name]}\n"
        with open(claude_md, "w", encoding="utf-8") as f:
            f.write(text)
    return agent_dir


def connect_github(token):
    if not re.fullmatch(r"(github_pat_|ghp_)[A-Za-z0-9_]{20,}", token):
        sys.exit("ОШИБКА: это не похоже на токен GitHub (он начинается с github_pat_). Скопируйте его заново.")
    path = os.path.join(HOME, ".gemini", "config", "mcp_config.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = load_mcp_config(path)
    data.setdefault("mcpServers", {})["github"] = {
        "serverUrl": "https://api.githubcopilot.com/mcp/",
        "headers": {"Authorization": f"Bearer {token}"},
        "disabled": False,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(path, 0o600)
    print("GitHub подключён ✅ Напишите агенту /new и попросите: «назови три моих репозитория на GitHub».")
    return True


def connect_chatplace(api_key):
    key = api_key.strip()
    if len(key) < 16:
        sys.exit("ОШИБКА: API-ключ ChatPlace слишком короткий — скопируйте его целиком.")
    path = os.path.join(HOME, ".gemini", "config", "mcp_config.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = load_mcp_config(path)
    data.setdefault("mcpServers", {})["chatplace"] = {
        "serverUrl": "https://mcp.chatplace.io/mcp",
        "headers": {"Authorization": f"Bearer {key}"},
        "disabled": False,
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.chmod(path, 0o600)
    print("ChatPlace подключён ✅ Напишите агенту /new и попросите показать ваших ботов или воронки.")
    return True


def connect_google(address, app_password, ics_url, tz):
    path = os.path.join(HOME, ".grok-google.env")
    with open(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
        f.write(
            f"GMAIL_ADDRESS={address}\nGMAIL_APP_PASSWORD={app_password.replace(' ', '')}\n"
            f"GCAL_ICS_URL={ics_url}\nOWNER_TZ={tz}\n"
        )
    tool = os.path.join(BRIDGE, "google_mail.py")
    mail = sh([sys.executable, tool, "list", "1"])
    cal = sh([sys.executable, tool, "calendar", "1"]) if ics_url else None
    print("Почта:", "подключена ✅" if mail.returncode == 0 else "НЕ подключилась — проверьте адрес и пароль приложения")
    if cal is not None:
        print("Календарь:", "подключён ✅" if cal.returncode == 0 else "НЕ подключился — проверьте секретный адрес iCal")
    return mail.returncode == 0


def set_owner_tz(zone):
    try:
        ZoneInfo(zone)
    except Exception:
        sys.exit(f"ОШИБКА: не знаю часовой пояс «{zone}». Примеры: Europe/Moscow, Asia/Bangkok, Asia/Almaty")
    global FRESH
    FRESH = True
    cfg = load_cfg()
    cfg["owner_tz"] = zone
    save_cfg(cfg)
    for name, a in cfg["agents"].items():
        if a.get("source_engine") == "grok" and os.path.isfile(os.path.join(GROK_BRIDGE_SRC, f"{name}.env")):
            p = gather_grok_env(os.path.join(GROK_BRIDGE_SRC, f"{name}.env"))
        else:
            p = gather_claude(a["live"], name)
        if p:
            p["tz"] = zone
            apply(p)
    print(f"Часовой пояс владельца для всей команды: {zone}. Агенты пересобраны.")


def set_group(name, chat_id):
    env_path = os.path.join(BRIDGE, f"{name}.env")
    if not os.path.isfile(env_path):
        sys.exit(f"ОШИБКА: нет агента «{name}» ({env_path})")
    if not re.fullmatch(r"-100\d{5,}", chat_id):
        sys.exit("ОШИБКА: id группы начинается с -100 (например -1001234567890).")
    allines = open(env_path, encoding="utf-8").readlines()
    vals = read_env_file(env_path)
    lines = [l for l in allines if not l.startswith(("GROUP_CHATS=", "BOT_USERNAME="))]
    token = vals.get("TELEGRAM_BOT_TOKEN", "")
    me = json.load(urllib.request.urlopen(f"https://api.telegram.org/bot{token}/getMe", timeout=20))["result"]
    groups = sorted({g for g in vals.get("GROUP_CHATS", "").split(",") if g} | {chat_id})
    with open(env_path, "w", encoding="utf-8") as f:
        f.writelines(lines + [f"GROUP_CHATS={','.join(groups)}\n", f"BOT_USERNAME={me['username']}\n"])
    os.chmod(env_path, 0o600)
    if not (SKIP_SYSTEMD or os.environ.get("GOOGLE_SKIP_SYSTEMD")):
        sh(["systemctl", "restart", f"{SVC}@{name}"])
    print(f"Куратор «{name}» (@{me['username']}) теперь отвечает и в группе {chat_id}.")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument(
        "cmd",
        choices=["setup", "login", "check-login", "plan", "apply", "switch", "back", "check",
                 "new", "tz", "group", "github", "chatplace", "google"],
    )
    ap.add_argument("args", nargs="*")
    ap.add_argument("--all", dest="all_agents", action="store_true", help="применить ко всей найденной команде")
    ap.add_argument("--model", dest="model", default=None, help="явная модель (gemini-4-neon-high / gemini-4-neon-medium)")
    a = ap.parse_args(argv)

    if a.cmd == "setup":
        return setup()
    if a.cmd == "login":
        return login()
    if a.cmd == "check-login":
        ok, info = check_agy_login()
        print("Google Antigravity: вход выполнен ✅\n" + info if ok else "Google Antigravity: НЕ готов — " + info)
        return 0 if ok else 1
    if a.cmd == "tz":
        if len(a.args) != 1:
            sys.exit("нужно: tz ЗОНА (например tz Europe/Moscow)")
        return set_owner_tz(a.args[0])
    if a.cmd == "group":
        if len(a.args) != 2:
            sys.exit("нужно: group ИМЯ_АГЕНТА ID_ГРУППЫ")
        return set_group(a.args[0], a.args[1])
    if a.cmd == "github":
        import getpass
        return connect_github(getpass.getpass("Вставьте токен GitHub (на экране не появится): ").strip())
    if a.cmd == "chatplace":
        import getpass
        return connect_chatplace(getpass.getpass("Вставьте API-ключ ChatPlace (на экране не появится): ").strip())
    if a.cmd == "google":
        import getpass
        addr = input("Адрес Gmail: ").strip()
        pw = getpass.getpass("Пароль приложения Google (16 букв): ").strip()
        ics = input("Секретный адрес календаря iCal (Enter — пропустить): ").strip()
        tz = input("Часовой пояс (Enter — Europe/Moscow): ").strip() or "Europe/Moscow"
        return connect_google(addr, pw, ics, tz)

    if a.cmd == "new":
        parts, err = clean_new_args(a.args)
        if err:
            sys.exit(err)
        if not (SKIP_LOGIN_CHECK or os.environ.get("GOOGLE_SKIP_LOGIN_CHECK")):
            ok, info = check_agy_login()
            if not ok:
                sys.exit("ОШИБКА входа Google Antigravity: " + info)
        global FRESH
        FRESH = True
        name = parts[0]
        agent_dir = new_agent(name, parts[1], parts[2], parts[3] if len(parts) == 4 else None)
        p = gather_claude(agent_dir, name, a.model)
        problems = show(p)
        if problems:
            sys.exit("ОШИБКА: " + "; ".join(problems))
        apply(p)
        switch(name)
        return 0

    if a.cmd in ("plan", "apply"):
        if a.all_agents or (a.cmd == "plan" and not a.args):
            items = discover_all(a.model)
            if not items:
                sys.exit("Агенты на сервере не найдены (проверены Grok, Claude и GPT/Hermes).")
        elif len(a.args) == 2 and re.fullmatch(r"[a-z0-9]+", a.args[1]):
            items = [gather_claude(a.args[0], a.args[1], a.model)]
        else:
            sys.exit("нужно: --all или AGENT_DIR NAME (имя — маленькие латинские буквы и цифры)")
        problems = []
        for p in items:
            problems.extend(show(p))
        if problems:
            sys.exit("ОШИБКА: " + "; ".join(problems))
        if a.cmd == "apply":
            for p in items:
                apply(p)
        else:
            print(f"Найдено агентов: {len(items)}. Ничего не записано. Запись: {CMD} apply --all")
        return 0

    if a.cmd in ("switch", "back", "check"):
        cfg = load_cfg()
        names = sorted(cfg["agents"]) if a.all_agents else a.args
        if not names:
            sys.exit(f"нужно: {a.cmd} --all или {a.cmd} ИМЯ")
        fn = {"switch": switch, "back": back, "check": check}[a.cmd]
        for nm in names:
            fn(nm)
        return 0


if __name__ == "__main__":
    sys.exit(main())
