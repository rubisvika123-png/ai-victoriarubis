#!/usr/bin/env python3
"""Telegram <-> Cursor CLI bridge: one bot = one agent folder on Grok (Vika 24.11.2026).

Long-polls Telegram, accepts messages only from ALLOWED_CHAT, runs
`agent -p --resume <session>` in the agent's folder and sends the answer back.
Voice -> Groq Whisper text, photo/document -> saved file path in the prompt.
/new starts a fresh conversation. Messages that arrive while the agent works
are queued and answered in order.

Env (bridge.env per bot): TELEGRAM_BOT_TOKEN, ALLOWED_CHAT, AGENT_DIR, MODEL,
GROQ_API_KEY (optional), STATE_DIR.
"""
import json
import re
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import tasks  # noqa: E402  handoffs + schedules (Vika 24.11)

def resolve_agy_bin(override=None):
    """Find Google Antigravity CLI (`agy`): env override → user local → system → legacy /opt/agy-test → PATH."""
    candidates = [
        override or os.environ.get("AGY_BIN", ""),
        os.path.expanduser("~/.local/bin/agy"),
        "/usr/local/bin/agy",
        "/opt/agy-test/agy",
        shutil.which("agy") or "",
    ]
    for path in candidates:
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return os.path.expanduser("~/.local/bin/agy")


AGENT_BIN = os.path.expanduser("~/.local/bin/agent")
AGY_BIN = resolve_agy_bin()  # Google Antigravity; only when BACKEND=agy
TG_LIMIT = 4000
LIVE_MAX = 300 * 1024  # live.log is rotated past this size
TIMEOUT = int(os.environ.get("TURN_TIMEOUT", "1800"))  # montage agents can set 3600 in their env (26.11)
ALBUM_WAIT = 3  # seconds to wait for the rest of an album
MEDIA_WAIT = 60  # a photo/video/file without words waits this long for the owner's voice/text task (Tatyana 01.12)
FETCH_WAITS = (0, 1, 2, 4, 8)  # retries on transient Telegram download resets (Vika 15.12)


def media_only(text):
    """True when the owner sent only files (photo/video/document/album) and no words yet."""
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    return bool(lines) and all(l.startswith(("[фото", "[видео", "[файл", "[гифка", "[альбом")) for l in lines)
RULES_IDLE = 30 * 60  # quiet minutes before a fresh session picks up new rules
KILL_GRACE = 30  # seconds past the deadline before a silent agent process is killed


def tg(token, method, **params):
    data = urllib.parse.urlencode(params).encode()
    url = f"https://api.telegram.org/bot{token}/{method}"
    with urllib.request.urlopen(url, data, timeout=70) as r:
        return json.load(r)


def chunks(text, size=TG_LIMIT):
    """Split on paragraph/line boundaries so Telegram's 4096 limit never cuts a word."""
    text = text.strip() or "(пустой ответ)"
    out = []
    while len(text) > size:
        cut = text.rfind("\n", 0, size)
        if cut < size // 2:
            cut = text.rfind(" ", 0, size)
        if cut <= 0:
            cut = size
        out.append(text[:cut].rstrip())
        text = text[cut:].lstrip()
    out.append(text)
    return out


def md_to_html(text):
    """Markdown → Telegram HTML: **bold**/__bold__, # headings → bold, `code`, - bullets, links."""
    import html as _h
    import re
    t = _h.escape(text, quote=False)
    t = re.sub(r"```[a-zA-Z]*\n(.*?)```", lambda m: "<pre>" + m.group(1) + "</pre>", t, flags=re.S)
    t = re.sub(r"`([^`\n]+)`", r"<code>\1</code>", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s*(.+?)\s*#*$", r"<b>\1</b>", t, flags=re.M)
    t = re.sub(r"\*\*(.+?)\*\*|__(.+?)__", lambda m: "<b>" + (m.group(1) or m.group(2)) + "</b>", t, flags=re.S)
    t = re.sub(r"(?<![\w*])\*(?!\s)([^*\n]+?)\*(?![\w*])", r"<i>\1</i>", t)
    t = re.sub(r"\[([^\]\n]+)\]\((https?://[^)\s]+)\)", r'<a href="\2">\1</a>', t)
    t = re.sub(r"^(\s*)[-*]\s+", r"\1• ", t, flags=re.M)
    t = re.sub(r"^\s*-{3,}\s*$", "", t, flags=re.M)
    return t


SEND_EXT = (".mp4", ".mov", ".jpg", ".jpeg", ".png", ".pdf", ".docx", ".xlsx")
TG_FILE_MAX = 50 * 1024 * 1024


LIMIT_WORDS = re.compile(r"usage limit|rate limit|quota|limit (reached|exceeded)|out of (credits|requests)|upgrade your plan|payment method|buy credits|лимит", re.I)


def tables_to_text(text):
    """Telegram can't show Markdown tables (24.11: the owner got «| --- | --- |» pipes). Turn each table into lines:
    «Вылет: Vietjet — 18:00 · Scoot — 18:55»."""
    lines, out, i = text.split("\n"), [], 0
    cells = lambda l: [c.strip() for c in l.strip().strip("|").split("|")]
    while i < len(lines):
        if lines[i].lstrip().startswith("|") and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
            head = cells(lines[i])
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                row = cells(lines[i])
                label, vals = row[0], row[1:]
                pairs = [f"{h} — {v}" if h else v for h, v in zip(head[1:], vals) if v]
                out.append(f"{label}: " + " · ".join(pairs) if label else " · ".join(pairs))
                i += 1
            continue
        out.append(lines[i])
        i += 1
    return "\n".join(out)


def friendly_error(raw):
    """Agent errors in plain words for the owner (Vika's hard rule: she must never guess why an agent is mute).
    A spent Grok/Cursor subscription limit is said as such; anything else keeps the raw tail for diagnosis."""
    days = re.search(r"resets in (\d+) day", raw or "", re.I)
    if re.search(r"weekly|payment method|buy credits", raw or "", re.I):
        when = f"Cursor пишет, что он обновится через {days.group(1)} дн." if days else "Он обновляется раз в неделю."
        return ("Кончился недельный лимит подписки Grok (Cursor) — он общий на всех агентов, поэтому сейчас молчат все. "
                f"{when} Срочно платить никуда не нужно — можно дождаться обновления. Подробность для техспеца: " + (raw or "")[-300:])
    if LIMIT_WORDS.search(raw or ""):
        return ("Лимит подписки Grok сейчас исчерпан — агент не может ответить, пока он не обновится. "
                "Сообщение я сохранил: напишите ещё раз чуть позже. Подробность для техспеца: " + (raw or "")[-300:])
    return "Ошибка агента: " + (raw or "")[-1500:]


CURSOR_BLOCK = re.compile(r"add a payment method|weekly usage limit|usage limit reached|buy credits", re.I)


def limit_answer(answer):
    """Cursor sometimes returns its limit notice as a normal answer, not an error (03-04.12 Анастасия и Анна got
    «Add a payment method to continue» and asked what to pay for). Only a short answer made of that notice is replaced."""
    a = (answer or "").strip()
    return friendly_error(a) if a and len(a) <= 300 and CURSOR_BLOCK.search(a) else None


def hide_paths(text, files):
    """The owner sees the file itself, not where it lies on the server (26.11 Татьяна English: «все агенты вставляют пути
    к файлам», asking them to stop did not stick — the path was how the bridge knew what to send)."""
    import re
    for p in sorted(files, key=len, reverse=True):
        names = {p, p.replace(os.path.expanduser("~"), "~", 1)}
        for n in names:
            text = re.sub(r"[`«\"']?" + re.escape(n) + r"[`»\"']?", "", text)
    lines = [re.sub(r"[ \t]{2,}", " ", l).rstrip() for l in text.split("\n")]
    lines = [l for l in lines if l.strip(" -•:—→") or not l.strip()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def fit_video(path, limit=TG_FILE_MAX - 3 * 1024 * 1024):
    """A finished reel over Telegram's 50 MB bot limit used to vanish: the bridge skipped it and only the path stayed in
    the chat (26.11 Татьяна English, 77 MB). Re-encode a copy to fit; the original stays on the server untouched."""
    if os.path.getsize(path) <= TG_FILE_MAX:
        return path
    try:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                                   capture_output=True, text=True, timeout=60).stdout.strip())
    except (ValueError, OSError, subprocess.SubprocessError):
        return None
    kbps = max(300, int(limit * 8 / 1000 / max(dur, 1)) - 160)  # video bitrate, leaving room for 128k audio
    out = os.path.join(os.path.dirname(path), os.path.splitext(os.path.basename(path))[0] + "-tg.mp4")
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", path, "-c:v", "libx264", "-preset", "veryfast",
                        "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{kbps * 2}k",
                        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", out], capture_output=True, timeout=1800)
    return out if r.returncode == 0 and os.path.isfile(out) and os.path.getsize(out) <= TG_FILE_MAX else None



def upload_method(path, as_document=False):
    """Playable video by default. as_document keeps the original bytes (no Telegram recompress)."""
    if not as_document and path.lower().endswith((".mp4", ".mov")):
        return "sendVideo", "video"
    return "sendDocument", "document"


def upload_failed(stdout):
    """Telegram's answer to sendVideo/sendDocument; None when the file arrived, else a short reason.
    02.12 Татьяна: «первый вижу, остальные три не пришли» — curl's answer was never read, so a failed
    or slow upload was silent and the agent guessed why."""
    try:
        r = json.loads(stdout or "")
    except ValueError:
        return "нет ответа от Телеграма"
    if r.get("ok"):
        return None
    return str(r.get("description") or "ошибка Телеграма")[:120]



CHECK_EXT = (".jpg", ".jpeg", ".png", ".mp4", ".mov")
CHECK_SKIP = ("report", "group")  # reports go to another agent, the course chat has its own curator rules
CHECK_PROMPT = (
    "ПРОВЕРКА ПЕРЕД ОТПРАВКОЙ (пишет мост, не владелец). Ты собираешься отправить владельцу картинки или ролики. "
    "Владелец их ещё НЕ видел.\n\nЗадача владельца: «{task}»\n\nОткрой и посмотри глазами каждый файл "
    "(для роликов мост сделал кадры из начала, середины и конца):\n{files}\n\n"
    "Сверь с задачей и со своими чек-листами и правилами владельца в agent-memory. Ищи: лишние или служебные слова "
    "на картинке (названия цветов, подсказки из задания), опечатки, обрезанный или наложенный текст, не тот файл, "
    "ролик без монтажа или субтитров, если нужен готовый, не та тема или дата.\n"
    "Всё верно — ответь одним словом: ОК.\n"
    "Нашёл ошибку — исправь файл и напиши владельцу ответ заново ЦЕЛИКОМ (с путями к исправленным файлам), "
    "как будто прошлого ответа не было. Новую ошибку правилом запиши в свой чек-лист."
)


def is_ok_verdict(text):
    """The self-check said «nothing to fix»: ОК / OK first, nothing that looks like a fix."""
    return bool(re.match(r"\s*(ок|ok)\b", text or "", re.I))


def video_frames(path, out_dir, n=3):
    """Frames from the start, middle and end of a video — Grok sees pictures, not videos (02.12)."""
    os.makedirs(out_dir, exist_ok=True)
    try:
        dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path],
                                   capture_output=True, text=True, timeout=60).stdout.strip())
    except (ValueError, OSError, subprocess.SubprocessError):
        return []
    base = os.path.splitext(os.path.basename(path))[0]
    out = []
    for i, frac in enumerate((0.15, 0.5, 0.85)[:n], 1):
        f = os.path.join(out_dir, f"{base}-kadr{i}.jpg")
        try:
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{dur * frac:.2f}", "-i", path, "-frames:v", "1",
                            "-vf", "scale=720:-2", "-q:v", "4", f], capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError):
            continue
        if os.path.isfile(f) and os.path.getsize(f) > 0:
            out.append(f)
    return out

def files_in(text, base):
    """Existing deliverable files the answer mentions (absolute or relative to the agent dir)."""
    import re
    out = []
    for m in re.findall(r"[\w./~-]+\.(?:mp4|mov|jpe?g|png|pdf|docx|xlsx)\b", text, re.I):
        p = os.path.expanduser(m if m.startswith(("/", "~")) else os.path.join(base, m))
        big_video = p.lower().endswith((".mp4", ".mov")) and os.path.isfile(p)  # too big → fit_video() shrinks a copy
        if os.path.isfile(p) and p not in out and (os.path.getsize(p) <= TG_FILE_MAX or big_video):
            out.append(p)
    return out


def files_to_send(files):
    """11.12 Татьяна English, агент мебели: the answer listed 4 reels and a pile of frame jpgs.
    Only the first 5 paths were attached and stripped, so the reels stayed in the chat as bare
    server addresses. Send the videos. Frames are how the agent looked, not a second delivery.
    With no video, keep the old cap of 5 pictures or documents."""
    videos = [f for f in files if f.lower().endswith((".mp4", ".mov"))]
    if videos:
        return videos[:8]
    return files[:5]


def parse_stream(stdout):
    """`--output-format stream-json`: the owner gets only the text written AFTER the last tool
    call — earlier assistant text is narration («сначала сверюсь с памятью…», Vika 24.11)."""
    segments, after_tool, sid, is_error, result = [], [], None, False, None
    for line in stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        t = obj.get("type")
        if t == "assistant":
            text = "".join(c.get("text", "") for c in obj.get("message", {}).get("content", [])
                           if c.get("type") == "text")
            if text.strip():
                segments.append(text)
                after_tool.append(text)
        elif t == "tool_call":
            after_tool = []
        elif t == "result":
            sid, is_error, result = obj.get("session_id"), obj.get("is_error", False), obj.get("result")
    if result is None and not segments:
        return parse_result(stdout)
    answer = "".join(after_tool).strip() or (segments[-1].strip() if segments else (result or ""))
    return answer, sid, is_error


def parse_result(stdout):
    """Cursor `--output-format json` prints one result object; take the last JSON line."""
    for line in reversed(stdout.strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if obj.get("type") == "result":
                return obj.get("result") or "", obj.get("session_id"), obj.get("is_error", False)
    return stdout.strip()[-3000:], None, True


class Acp:
    """One long-lived `agent acp` process (Agent Client Protocol, JSON-RPC over stdio)."""

    def __init__(self, cwd, bin_path=None):
        self.cwd = cwd
        self.bin = bin_path or AGENT_BIN
        self.p = subprocess.Popen([self.bin, "acp"], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, bufsize=1)
        self.n = 0
        self.session = None
        self.call("initialize", {"protocolVersion": 1, "clientCapabilities": {}}, 60)

    def alive(self):
        return self.p.poll() is None

    def kill(self):
        try:
            self.p.kill()
            self.p.wait(timeout=5)
        except Exception:
            pass

    def _send(self, obj):
        self.p.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.p.stdin.flush()

    def call(self, method, params, timeout, on_update=None):
        self.n += 1
        rid = self.n
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        deadline = time.time() + timeout
        # readline() blocks: a silent hang would never reach the deadline check (Grok review 24.11)
        killer = threading.Timer(timeout + KILL_GRACE, self.p.kill)
        killer.daemon = True
        killer.start()
        try:
          while True:
            if time.time() > deadline:
                self._send({"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": self.session}})
                raise subprocess.TimeoutExpired(method, timeout)
            line = self.p.stdout.readline()
            if not line:
                if time.time() > deadline:
                    raise subprocess.TimeoutExpired(method, timeout)
                raise RuntimeError("acp process exited")
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("id") == rid and ("result" in o or "error" in o):
                if "error" in o:
                    raise RuntimeError(f"{method}: {o['error']}")
                return o["result"]
            if o.get("method") == "session/update" and on_update:
                on_update(o["params"].get("update", {}))
            elif o.get("method") == "session/request_permission" and "id" in o:
                # the copy runs with --force semantics: allow tool calls (it has no secrets beyond its own)
                opts = o["params"].get("options", [])
                oid = next((x["optionId"] for x in opts if "allow" in x.get("kind", "")),
                           opts[0]["optionId"] if opts else None)
                self._send({"jsonrpc": "2.0", "id": o["id"],
                            "result": {"outcome": {"outcome": "selected", "optionId": oid}}})
            elif "method" in o and "id" in o:
                self._send({"jsonrpc": "2.0", "id": o["id"], "error": {"code": -32601, "message": "not supported"}})
        finally:
            killer.cancel()

    def open(self, sid=None):
        if sid:
            try:
                self.call("session/load", {"sessionId": sid, "cwd": self.cwd, "mcpServers": []}, 120)
                self.session = sid
                return
            except Exception:
                pass
        self.session = self.call("session/new", {"cwd": self.cwd, "mcpServers": []}, 120)["sessionId"]

    def use_model(self, model):
        """Neon effort. xhigh is checked before high: the id gemini-4-neon-xhigh ends with -high."""
        level = "high"
        for name in ("xhigh", "medium", "low", "high"):
            if (model or "").endswith("-" + name):
                level = name
                break
        self.call("session/set_config_option",
                  {"sessionId": self.session, "configId": "thought_level", "value": level}, 30)

    def prompt(self, text, timeout, on_event=None):
        """Owner gets only the text after the last tool call — earlier text is narration.
        on_event(kind, text) feeds the live log of the agent's «room» (Vika 30.11)."""
        state = {"after": []}

        def upd(u):
            kind = u.get("sessionUpdate")
            if on_event:
                try:
                    if kind == "tool_call":
                        on_event("tool", u.get("title") or u.get("kind") or "действие")
                    elif kind == "agent_message_chunk":
                        on_event("text", (u.get("content") or {}).get("text", ""))
                except Exception:
                    pass
            if kind == "agent_message_chunk":
                state["after"].append((u.get("content") or {}).get("text", ""))
            elif kind in ("tool_call", "tool_call_update") and state["after"]:
                if kind == "tool_call":
                    state["after"] = []
        self.call("session/prompt", {"sessionId": self.session, "prompt": [{"type": "text", "text": text}]},
                  timeout, upd)
        return "".join(state["after"]).strip() or "(агент выполнил задачу без текстового ответа)"


class ClaudeStream:
    """Persistent Claude Code (`claude -p --input-format stream-json`) — the GLM copies run on it,
    because Claude Code channels (our Telegram plugin) are off with an API-key login (24.11)."""

    def __init__(self, cwd, model="opus"):
        self.cwd, self.model, self.session, self.p = cwd, model, None, None

    def alive(self):
        return self.p is not None and self.p.poll() is None

    def kill(self):
        if self.p:
            try:
                self.p.kill()
                self.p.wait(timeout=5)
            except Exception:
                pass

    def open(self, sid=None):
        cmd = ["claude", "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
               "--dangerously-skip-permissions", "--model", self.model]
        if sid:
            cmd += ["--resume", sid]
        env = dict(os.environ, IS_SANDBOX="1", PATH=os.path.expanduser("~/.local/bin") + ":" + os.environ.get("PATH", ""))
        self.p = subprocess.Popen(cmd, cwd=self.cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.DEVNULL, text=True, bufsize=1, env=env)
        self.session = sid or "pending"

    def prompt(self, text, timeout):
        self.p.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": text}},
                                      ensure_ascii=False) + "\n")
        self.p.stdin.flush()
        deadline, after = time.time() + timeout, []
        killer = threading.Timer(timeout + KILL_GRACE, self.p.kill)  # a silent hang never reaches the deadline check
        killer.daemon = True
        killer.start()
        while True:
            if time.time() > deadline:
                self.kill()
                raise subprocess.TimeoutExpired("claude", timeout)
            line = self.p.stdout.readline()
            if not line:
                raise RuntimeError("claude process exited")
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") == "assistant":
                for c in (o.get("message") or {}).get("content") or []:
                    if c.get("type") == "text":
                        after.append(c.get("text", ""))
                    elif c.get("type") == "tool_use":
                        after = []
            elif o.get("type") == "result":
                self.session = o.get("session_id") or self.session
                killer.cancel()
                return "".join(after).strip() or (o.get("result") or "").strip() or "(готово)"


# Owner's name as the agent hears it: ours «Виктория»; a student's bridge gets OWNER_FORMS=владелец|владельца|владельцу
# from the migrator (25.11: student agents were told «передал по просьбе Виктории»). nominative|genitive|dative.
def parse_owner_forms(raw=None):
    val = (raw if raw is not None else os.environ.get("OWNER_FORMS", "")).strip() or "Виктория|Виктории|Виктории"
    parts = [p.strip() for p in val.split("|")]
    while len(parts) < 3:
        parts.append(parts[0] if parts else "владелец")
    return tuple(parts[:3])


OWNER_NOM, OWNER_GEN, OWNER_DAT = parse_owner_forms()


class Bridge:
    def __init__(self, env):
        self.token = env["TELEGRAM_BOT_TOKEN"]
        # ALLOWED_CHAT may list several owners «id1,id2» (30.11: a student shares her team with a partner).
        # The first is the main owner: reminders, schedules and reports go there; each person gets answers in own chat.
        owners = [x.strip() for x in str(env["ALLOWED_CHAT"]).split(",") if x.strip()]
        self.chat, self._owners = owners[0], set(owners)
        # Curator mode (26.11): also answer in these course groups — students freely, the owner only on @mention
        self.groups = {g.strip() for g in env.get("GROUP_CHATS", "").split(",") if g.strip()}
        self.bot_username = env.get("BOT_USERNAME", "")
        self.dir = env["AGENT_DIR"]
        self.model = env.get("MODEL", "grok-4.7-medium")
        self.backend = env.get("BACKEND", "cursor")
        self.groq = env.get("GROQ_API_KEY", "")
        self.state_dir = env.get("STATE_DIR", os.path.expanduser("~/bridge/state"))
        self.agent = os.path.basename(self.state_dir.rstrip("/")).replace("state-", "", 1)
        os.makedirs(os.path.join(self.state_dir, "inbox"), exist_ok=True)
        self.session_file = os.path.join(self.state_dir, "session.txt")
        self.offset_file = os.path.join(self.state_dir, "offset.txt")
        self.queue = []
        self.bg_queue = []
        self.albums, self.album_timers = {}, {}
        self.lock = threading.Lock()
        self._live_lock = threading.Lock()
        self._pending_lock = threading.Lock()
        self.wake = threading.Event()
        self.bg_wake = threading.Event()
        self.answering = False  # True while a turn is being answered, even though that item already left the queue
        self.bg_current = None
        self.bg_answering = False
        # Reels must arrive as a file: Telegram recompresses sendVideo (Vika 03.10). Opt-in per agent.
        self.video_as_document = env.get("VIDEO_AS_DOCUMENT", "") == "1"

    @property
    def owners(self):  # tests build bridges without __init__ and set only .chat
        return getattr(self, "_owners", None) or {self.chat}

    # --- live log: what the agent is doing right now (`grok <имя>` shows it, Vika 30.11) ---
    def live(self, text):
        path = os.path.join(self.state_dir, "live.log")
        lock = getattr(self, "_live_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            try:
                if os.path.getsize(path) > LIVE_MAX:
                    os.replace(path, path + ".1")
            except OSError:
                pass
            try:
                with open(path, "a", encoding="utf-8") as f:
                    for i, line in enumerate(str(text).strip().splitlines() or [""]):
                        f.write((time.strftime("%H:%M:%S") + " " if i == 0 else "         ") + line + "\n")
            except OSError:
                pass
        finally:
            if lock is not None:
                lock.release()

    def on_event(self, kind, text):
        if kind == "tool":
            self._writing = False
            self.live("🔧 " + short(text, 160))
        elif kind == "text" and text.strip() and not getattr(self, "_writing", False):
            self._writing = True
            self.live("✍️ пишет ответ…")

    # --- state -------------------------------------------------------------
    def _read(self, path):
        try:
            return open(path).read().strip()
        except OSError:
            return ""

    def _write(self, path, value):
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(value)
        os.replace(tmp, path)

    # --- telegram in --------------------------------------------------------
    def download(self, file_id, suffix):
        info = tg(self.token, "getFile", file_id=file_id)["result"]
        self._dl = getattr(self, "_dl", 0) + 1  # album parts arrive in the same millisecond
        path = os.path.join(self.state_dir, "inbox", f"{int(time.time()*1000)}-{self._dl}{suffix}")
        url = f"https://api.telegram.org/file/bot{self.token}/{info['file_path']}"
        tmp = path + ".tmp"
        try:
            with urllib.request.urlopen(url, timeout=60) as r, open(tmp, "wb") as f:
                while True:
                    chunk = r.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
        return path

    def fetch(self, media, suffix):
        """Download a Telegram file; Bot API refuses files over 20 MB, say so instead of dropping the message."""
        if (media.get("file_size") or 0) > 20 * 1024 * 1024:
            mb = round(media["file_size"] / 1024 / 1024)
            return f"НЕ СКАЧАН: файл {mb} МБ, Телеграм-бот не может скачать больше 20 МБ — попроси прислать ссылкой (Яндекс Диск, Google Диск)"
        last_err = None
        for i, wait in enumerate(FETCH_WAITS, 1):
            if wait:
                time.sleep(wait)
            try:
                return self.download(media["file_id"], suffix)
            except urllib.error.HTTPError as e:
                last_err = e
                if 400 <= e.code < 500 and e.code != 429:
                    break
                print(f"fetch failed (try {i}/{len(FETCH_WAITS)}):", e, file=sys.stderr, flush=True)
            except Exception as e:
                last_err = e
                print(f"fetch failed (try {i}/{len(FETCH_WAITS)}):", e, file=sys.stderr, flush=True)
        return f"НЕ СКАЧАН: ошибка загрузки ({last_err})"

    def groq_key(self):
        """The voice key may be added later (course lesson «навыки и голосовые», 25.11): re-read the bridge's own
        env file, so the agent or the owner adds GROQ_API_KEY=… there and voice works without a restart."""
        if not self.groq:
            envf = os.path.join(os.path.dirname(self.state_dir.rstrip("/")), f"{self.agent}.env")
            try:
                for line in open(envf, encoding="utf-8"):
                    if line.startswith("GROQ_API_KEY="):
                        self.groq = line.split("=", 1)[1].strip()
            except OSError:
                pass
        return self.groq

    def _post_stt(self, url, path, headers=(), extra_form=(), timeout=180):
        cmd = ["curl", "-s", "-m", str(timeout), "-w", "\n%{http_code}", url]
        for h in headers:
            cmd += ["-H", h]
        cmd += ["-F", f"file=@{path}", "-F", "language=ru", "-F", "response_format=text"]
        for f in extra_form:
            cmd += ["-F", f]
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode != 0 or "\n" not in r.stdout:
            return None
        body, code = r.stdout.rsplit("\n", 1)
        if code.strip() != "200":
            return None
        return body.strip() or None

    def transcribe(self, path):
        local_url = getattr(self, "local_stt_url", None)
        if local_url is None:
            local_url = os.environ.get("LOCAL_STT_URL", "http://127.0.0.1:8799/v1/audio/transcriptions")
        if local_url:
            text = self._post_stt(local_url, path)
            if text:
                return text
        if not self.groq_key():
            return None
        return self._post_stt(
            "https://api.groq.com/openai/v1/audio/transcriptions",
            path,
            headers=(f"Authorization: Bearer {self.groq}",),
            extra_form=("model=whisper-large-v3",),
            timeout=120,
        )

    def quote_context(self, msg):
        """Return a bracketed line with the text of the quoted/replied-to Telegram message, or ''."""
        reply = msg.get("reply_to_message")
        partial = ((msg.get("quote") or {}).get("text") or "").strip()
        if not isinstance(reply, dict) and not partial:
            return ""
        frm = (reply.get("from") or {}) if isinstance(reply, dict) else {}
        if frm.get("is_bot"):
            author = "твоё прошлое сообщение"
        else:
            author = " ".join(x for x in (frm.get("first_name"), frm.get("last_name")) if x).strip() or "прошлое сообщение"
        if partial:
            q = partial
            label = f"цитата из {author}"
        else:
            q = (reply.get("text") or reply.get("caption") or "").strip()
            if not q:
                if reply.get("photo"):
                    q = "фото"
                elif reply.get("voice") or reply.get("audio"):
                    q = "голосовое"
                elif reply.get("video"):
                    q = "видео"
                elif reply.get("video_note"):
                    q = "видео-кружок"
                elif reply.get("document"):
                    fname = (reply["document"].get("file_name") or "").strip()
                    q = f"файл {fname}".strip()
            label = f"ответ на {author}"
        if not q:
            return ""
        if len(q) > 1500:
            q = q[:1500].rstrip() + "…"
        return f"[{label}: «{q}»]"

    def to_prompt(self, msg):
        """Turn a Telegram message into the text the agent sees; None = ignore."""
        parts = []
        if msg.get("voice") or msg.get("audio"):
            v = msg.get("voice") or msg.get("audio")
            path = self.fetch(v, ".ogg")
            text = None if path.startswith("НЕ СКАЧАН") else self.transcribe(path)
            parts.append(f"[голосовое, расшифровка] {text}" if text else f"[голосовое, файл {path}, расшифровать не удалось]")
        if msg.get("photo"):
            path = self.fetch(msg["photo"][-1], ".jpg")
            parts.append(f"[фото: {path} — открой и посмотри]")
        if msg.get("document"):
            d = msg["document"]
            path = self.fetch(d, os.path.splitext(d.get("file_name", ""))[1] or ".bin")
            parts.append(f"[файл {d.get('file_name', '')}: {path}]")
        for key, label in (("video", "видео"), ("video_note", "видео-кружок"), ("animation", "гифка")):
            if msg.get(key):  # 24.11: videos were silently dropped, montazher saw only «смонтируй»
                v = msg[key]
                path = self.fetch(v, os.path.splitext(v.get("file_name", ""))[1] or ".mp4")
                parts.append(f"[{label}: {path}]")
        text = msg.get("text") or msg.get("caption")
        if text:
            parts.append(text)
        if not parts:
            return None
        quoted = self.quote_context(msg)
        if quoted:
            parts.insert(0, quoted)
        return "\n".join(parts)

    # --- agent --------------------------------------------------------------
    def record_sent_answer(self, answer):
        """Full text of Olya's reply, so the course watch can see she sent the ready step without waking Denis."""
        if self.agent != "olya":
            return
        path = os.path.join(self.state_dir, "answers.jsonl")
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": time.time(), "text": answer}, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def ask(self, prompt):
        """Persistent ACP agent first (no 10-30 s cold start per message, Vika 24.11);
        the one-shot CLI stays as a fallback if ACP breaks."""
        try:
            self.refresh_if_rules_changed()
            sid = self._read(self.session_file)
            if self.backend == "claude":
                if not getattr(self, "acp", None) or not self.acp.alive() or (not sid and self.acp.session not in (None, "pending") and sid != self.acp.session):
                    if getattr(self, "acp", None):
                        self.acp.kill()
                    self.acp = ClaudeStream(self.dir, self.model)
                    self.acp.open(sid or None)
                answer = self.acp.prompt(prompt, TIMEOUT)
                self._write(self.session_file, self.acp.session)
                return answer, False
            agy = self.backend == "agy"
            bin_path = AGY_BIN if agy else AGENT_BIN
            if not getattr(self, "acp", None) or not self.acp.alive() or getattr(self.acp, "bin", None) != bin_path:
                if getattr(self, "acp", None):
                    self.acp.kill()
                self.acp = Acp(self.dir, bin_path)
            if not sid or sid != self.acp.session:
                self.acp.open(sid or None)
                if agy:
                    self.acp.use_model(self.model)
                self._write(self.session_file, self.acp.session)
            return self.acp.prompt(prompt, TIMEOUT, self.on_event), False
        except subprocess.TimeoutExpired:
            raise
        except Exception as e:
            print("acp failed, falling back to -p:", e, file=sys.stderr, flush=True)
            try:
                self.acp.kill()
            except Exception:
                pass
            self.acp = None
            self._write(self.session_file, "")
            return self.ask_oneshot(prompt)

    def refresh_if_rules_changed(self, now=None):
        """The rules file (CLAUDE.md) is rebuilt hourly by grok-sync.py, but a running agent session keeps the
        rules it started with (24.11: every rule fix needed a manual session reset). Start a fresh session when
        the rules changed AND the owner has been quiet for a while — never in the middle of a conversation."""
        now = now or time.time()
        try:
            mtime = os.path.getmtime(os.path.join(self.dir, "CLAUDE.md"))
        except OSError:
            return False
        started = getattr(self, "rules_seen", None)
        last = getattr(self, "last_turn", 0)
        self.last_turn = now
        if started is None:
            self.rules_seen = mtime
            return False
        if mtime > started and now - last >= RULES_IDLE:
            self.rules_seen = mtime
            self._write(self.session_file, "")
            if getattr(self, "acp", None):
                try:
                    self.acp.kill()
                except Exception:
                    pass
                self.acp = None
            return True
        return False

    def ask_oneshot(self, prompt):
        if self.backend == "agy":
            # agy's -p consumes the next argument, so the prompt must be last
            cmd = [AGY_BIN, "--dangerously-skip-permissions", "--model", self.model,
                   "--output-format", "stream-json", "-p"]
        else:
            cmd = [AGENT_BIN, "-p", "--trust", "--force", "--model", self.model, "--output-format", "stream-json"]
        session = self._read(self.session_file)
        if session:
            cmd += ["--resume", session]
        cmd.append(prompt)
        r = subprocess.run(cmd, cwd=self.dir, capture_output=True, text=True, timeout=TIMEOUT)
        answer, sid, is_error = parse_stream(r.stdout + ("\n" + r.stderr if r.returncode else ""))
        if sid:
            self._write(self.session_file, sid)
        return answer, is_error

    def ask_oneshot_isolated(self, prompt):
        """One-shot fallback for background scheduled tasks: never resumes or overwrites the main session."""
        if self.backend == "agy":
            cmd = [AGY_BIN, "--dangerously-skip-permissions", "--model", self.model,
                   "--output-format", "stream-json", "-p", prompt]
        elif self.backend == "claude":
            cmd = ["claude", "-p", "--output-format", "stream-json", "--verbose",
                   "--dangerously-skip-permissions", "--model", self.model, prompt]
        else:
            cmd = [AGENT_BIN, "-p", "--trust", "--force", "--model", self.model,
                   "--output-format", "stream-json", prompt]
        r = subprocess.run(cmd, cwd=self.dir, capture_output=True, text=True, timeout=TIMEOUT)
        answer, _, is_error = parse_stream(r.stdout + ("\n" + r.stderr if r.returncode else ""))
        return answer, is_error

    def ask_bg(self, prompt, on_event=None):
        """Run a scheduled background task in its own isolated session so Vika's chat is never blocked (16.12)."""
        proc = None
        try:
            if self.backend == "claude":
                proc = ClaudeStream(self.dir, self.model)
                proc.open(None)
                return proc.prompt(prompt, TIMEOUT), False
            agy = self.backend == "agy"
            bin_path = AGY_BIN if agy else AGENT_BIN
            proc = Acp(self.dir, bin_path)
            proc.open(None)
            if agy:
                proc.use_model(self.model)
            return proc.prompt(prompt, TIMEOUT, on_event), False
        except subprocess.TimeoutExpired:
            raise
        except Exception as e:
            print("bg acp failed, falling back to isolated oneshot:", e, file=sys.stderr, flush=True)
            return self.ask_oneshot_isolated(prompt)
        finally:
            if proc is not None:
                try:
                    proc.kill()
                except Exception:
                    pass

    # --- «Печатает…» bubble: a real message, so it shows in the chat list (Vika 24.11), deleted on answer ---
    def status_bubble(self, chat=None):
        chat = chat or self.chat
        self._bubble_chat = chat
        try:
            r = tg(self.token, "sendMessage", chat_id=chat, text="<i>Печатает…</i>", parse_mode="HTML",
                   disable_notification="true")
            mid = r["result"]["message_id"]
        except Exception:
            return None

        def later():  # long task: same wording as the Claude agents after 5 minutes
            time.sleep(300)
            if getattr(self, "_bubble", None) == mid:
                try:
                    tg(self.token, "editMessageText", chat_id=chat, message_id=mid,
                       text="<i>Ещё работаю…</i>", parse_mode="HTML")
                except Exception:
                    pass
        self._bubble = mid
        threading.Thread(target=later, daemon=True).start()
        return mid

    def drop_bubble(self, mid):
        self._bubble = None
        if mid:
            try:
                tg(self.token, "deleteMessage", chat_id=getattr(self, "_bubble_chat", None) or self.chat, message_id=mid)
            except Exception:
                pass

    def typing_loop(self, stop, chat=None):
        while not stop.is_set():
            try:
                tg(self.token, "sendChatAction", chat_id=chat or self.chat, action="typing")
            except Exception:
                pass
            stop.wait(5)

    def send(self, text, chat=None, reply_to=None):
        text = tables_to_text(text)
        chat = chat or self.chat
        mentioned = files_in(text, self.dir)
        files = files_to_send(mentioned)
        if mentioned:
            rels = []
            for f in mentioned:
                try:
                    rels.append(os.path.relpath(f, self.dir))
                except ValueError:
                    pass
            text = hide_paths(text, mentioned + rels) or ("Готово, файл ниже." if files else "Готово.")
        for part in chunks(text):
            extra = {"reply_to_message_id": reply_to, "allow_sending_without_reply": "true"} if reply_to else {}
            reply_to = None  # only the first part answers the student's message
            try:  # agents write Markdown; Telegram shows it raw («непонятные символы», Vika 24.11)
                tg(self.token, "sendMessage", chat_id=chat, text=md_to_html(part), parse_mode="HTML", **extra)
            except Exception:
                tg(self.token, "sendMessage", chat_id=chat, text=part, **extra)
            time.sleep(1)  # flood control: one message per second
        for path in files:
            if os.path.getsize(path) > TG_FILE_MAX:
                tg(self.token, "sendMessage", chat_id=chat,
                   text=f"Ролик «{os.path.basename(path)}» — {os.path.getsize(path) // 1048576} МБ, больше лимита Телеграма (50 МБ). "
                        "Ужимаю копию, пришлю через пару минут.")
                small = fit_video(path)
                if not small:
                    tg(self.token, "sendMessage", chat_id=chat,
                       text=f"Ролик получился {os.path.getsize(path) // 1048576} МБ — Телеграм не принимает от бота файлы больше 50 МБ, "
                            "а ужать его не вышло. Попросите агента сделать его легче (короче или в меньшем качестве).")
                    continue
                path = small
            # the agent can only print a path; the bridge delivers the file (montage reels, images)
            method, field = upload_method(path, getattr(self, "video_as_document", False))
            sent = subprocess.run(["curl", "-s", "-m", "300", f"https://api.telegram.org/bot{self.token}/{method}",
                                   "-F", f"chat_id={chat}", "-F", f"{field}=@{path}"], capture_output=True, text=True)
            why = upload_failed(sent.stdout)
            if why:
                tg(self.token, "sendMessage", chat_id=chat,
                   text=f"Файл «{os.path.basename(path)}» не дошёл ({why}). Напишите агенту «пришли ещё раз».")
            time.sleep(1)

    def worker(self):
        while True:
            self.wake.wait()
            with self.lock:
                if not self.queue:
                    self.wake.clear()
                    continue
                prompt = self.queue.pop(0)
            look_stop, status_id = (None, None)
            if prompt is not None:
                # Bare screenshots used to sit here for up to a minute with no «Печатает…» (Vika 10.12).
                look_stop, status_id = self.arm_screen_look(prompt)
                prompt = self.gather(prompt)
            if prompt is None:
                if look_stop:
                    look_stop.set()
                self.drop_bubble(status_id)
                self._writing = True  # warm-up text is not a turn: keep it out of the room log
                self.warmup()
                continue
            item = prompt if isinstance(prompt, dict) else {"kind": "vika", "text": prompt}
            prompt = self.render(item)
            self._write(os.path.join(self.state_dir, "origin.txt"), item["kind"])  # tasks.py anti ping-pong
            self.current = item if item["kind"] != "vika" else item["text"]
            stop = look_stop if look_stop is not None else threading.Event()
            group = item["kind"] == "group"
            quiet_ui = item["kind"] in ("group", "schedule", "report")
            if look_stop is None and not quiet_ui:  # screenshots already started this before the wait
                threading.Thread(target=self.typing_loop, args=(stop, item.get("chat")), daemon=True).start()
            if status_id is None and not quiet_ui:  # no «Печатает…» bubbles in group chats or background tasks
                status_id = self.status_bubble(item.get("chat"))
            started = time.time()
            self._writing = False
            self.answering = True
            self.live(f"📩 {LIVE_KIND.get(item['kind'], 'Задача')}: {short(item_text(item), 200)}")
            try:
                answer, is_error = self.ask(prompt)
                if is_error:
                    answer = self.plain_reminder(item) if item["kind"] == "remind" else friendly_error(answer)
                elif limit_answer(answer):
                    answer = self.plain_reminder(item) if item["kind"] == "remind" else limit_answer(answer)
            except subprocess.TimeoutExpired:
                answer = f"Агент думал дольше {TIMEOUT // 60} минут и был остановлен. Напишите ещё раз короче или /new."
            except Exception as e:  # never let one bad turn kill the bridge
                answer = f"Сбой моста: {e}"
            finally:
                stop.set()
            if item["kind"] == "remind" and answer.startswith(("Агент думал", "Сбой моста")):
                answer = self.plain_reminder(item)  # a reminder must arrive even if the agent failed
            elif not answer.startswith(("Агент думал", "Сбой моста")):
                answer = self.self_check(item, answer)  # look at pictures/videos before they go out (02.12)
            took = int(time.time() - started)
            full = item["kind"] == "room"  # the owner is reading the room: show the whole answer there
            self.record_sent_answer(answer)
            self.live(f"✅ Ответил за {took // 60} мин {took % 60} с:\n" + (answer[:3000] if full else short(answer, 300)))
            # per-turn timing for the Claude-vs-Grok speed comparison (Vika 24.11)
            with open(os.path.join(self.state_dir, "turns.tsv"), "a") as f:
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')}\t{time.time() - started:.0f}\t"
                        f"{len(prompt)}\t{len(answer)}\n")
            self.drop_bubble(status_id)
            self._write(os.path.join(self.state_dir, "origin.txt"), "vika")
            if item["kind"] == "report":
                self.current = None
                self.answering = False
                self._save_pending()
                continue  # Vika already got the result from the other agent's bot
            quiet = is_silence(answer) or is_schedule_silence(item, answer)  # before the «Задача от агента» prefix
            if not quiet:
                answer = strip_trailing_silence(answer)
            if item["kind"] == "handoff":
                answer = f"Задача от агента «{tasks.NAMES.get(item['from'], item['from'])}»:\n\n" + answer
                tasks.append(os.path.join(tasks.sdir(item["from"]), "inbox.jsonl"),
                             {"kind": "report", "from": self.agent, "text": answer[:3000]})
            if quiet or (group and is_silence(answer)):
                # 11.12 / 14.12 Vika: «МОЛЧУ», «NO_REPLY», and empty schedule acks («Готово.», «Нового нет.») are noise.
                self.current = None
                self.answering = False
                self._save_pending()
                continue
            self.deliver(answer, item.get("chat"), item.get("reply_to"))
            self.current = None  # only now: the answer is in Telegram (Grok review 24.11)
            self.answering = False
            self._save_pending()

    def bg_worker(self):
        """Concurrent worker for scheduled tasks so hourly checks never delay owner replies (Vika 16.12)."""
        while True:
            self.bg_wake.wait()
            with self.lock:
                if not self.bg_queue:
                    self.bg_wake.clear()
                    continue
                item = self.bg_queue.pop(0)
                self.bg_current = item
                self.bg_answering = True
            self._save_pending()
            prompt = self.render(item)
            started = time.time()
            writing = [False]

            def bg_event(kind, text):
                if kind == "tool":
                    writing[0] = False
                    self.live("🔧 [фон] " + short(text, 160))
                elif kind == "text" and text.strip() and not writing[0]:
                    writing[0] = True
                    self.live("✍️ [фон] пишет ответ…")

            self.live(f"📩 [фон] {LIVE_KIND.get(item['kind'], 'Задача')}: {short(item_text(item), 200)}")
            bg_failed = False
            try:
                answer, is_error = self.ask_bg(prompt, bg_event)
                if is_error:
                    answer = friendly_error(answer)
                elif limit_answer(answer):
                    answer = limit_answer(answer)
            except subprocess.TimeoutExpired:
                bg_failed = True
                answer = f"Таймаут фоновой задачи ({TIMEOUT // 60} мин) — остановлено."
                print("bg schedule timeout:", short(item_text(item), 120), file=sys.stderr, flush=True)
            except Exception as e:
                bg_failed = True
                answer = f"Сбой моста в фоне: {e}"
                print("bg schedule error:", e, file=sys.stderr, flush=True)
            took = int(time.time() - started)
            self.live(f"{'⚠️' if bg_failed else '✅'} [фон] Ответил за {took // 60} мин {took % 60} с:\n" + short(answer, 300))
            with open(os.path.join(self.state_dir, "turns.tsv"), "a") as f:
                f.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S')}\t{time.time() - started:.0f}\t"
                        f"{len(prompt)}\t{len(answer)}\n")
            quiet = bg_failed or is_silence(answer) or is_schedule_silence(item, answer)
            if not quiet:
                answer = strip_trailing_silence(answer)
                self.deliver(answer, item.get("chat"), item.get("reply_to"))
            with self.lock:
                self.bg_current = None
                self.bg_answering = False
            self._save_pending()

    def self_check(self, item, answer):
        """One look before a picture or video goes out (Vika 02.12: «чтобы Grok проверял сам за собой»).
        Tatyana got raw reels and «Olive / Terracotta» printed on a slide: the agent sent files it never looked at.
        Any failure here keeps the original answer — the check must never eat a finished result."""
        if item.get("kind") in CHECK_SKIP or os.environ.get("SELF_CHECK", "1") == "0":
            return answer
        media = [f for f in files_to_send(files_in(answer, self.dir)) if f.lower().endswith(CHECK_EXT)]
        if not media:
            return answer
        shots = []
        for f in media:
            if f.lower().endswith((".mp4", ".mov")):
                shots += video_frames(f, os.path.join(self.state_dir, "check"))
            else:
                shots.append(f)
        if not shots:
            return answer
        try:
            getattr(self, "live", lambda *a, **k: None)("🔎 Проверяет результат перед отправкой")
            verdict, is_error = self.ask(CHECK_PROMPT.format(task=str(item.get("text") or "")[:600],
                                                             files="\n".join(shots[:12])))
        except Exception as e:  # incl. TimeoutExpired
            print("self-check failed:", e, file=sys.stderr, flush=True)
            return answer
        if is_error or not (verdict or "").strip() or is_ok_verdict(verdict):
            return answer
        if not [f for f in files_in(verdict, self.dir) if f.lower().endswith(CHECK_EXT)]:
            # 09.12 Степан: the agent answered «SEND» instead of «ОК»; the bridge sent «SEND» to the owner and the
            # pictures were lost. A real fix re-sends the files; a reply without files is not a fix — keep the original.
            return answer
        return verdict

    def deliver(self, answer, chat=None, reply_to=None):
        """Send with retries; a failed send must not silently eat a finished answer."""
        for wait in (0, 5, 15, 30, 60, 120):
            time.sleep(wait)
            try:
                self.send(answer, chat, reply_to) if chat else self.send(answer)
                return True
            except Exception as e:
                print(f"send failed (retry after {wait}s):", e, file=sys.stderr, flush=True)
        with open(os.path.join(self.state_dir, "undelivered.txt"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%F %T") + "\n" + answer + "\n---\n")
        return False

    def render(self, item):
        """Text the agent sees for a queue item (Vika's own message, a handed task, a report, a schedule)."""
        who = tasks.NAMES.get(item.get("from", ""), item.get("from", ""))
        if item["kind"] == "handoff":
            return (f"ЗАДАЧА ОТ АГЕНТА «{who}» (передал по просьбе {OWNER_GEN}): {item['text']}\n\n"
                    f"Сделай. Твой ответ сам уйдёт {OWNER_DAT} в твой бот, а отправителю — отчёт. Дальше по цепочке не передавай.")
        if item["kind"] == "report":
            return (f"ОТЧЁТ ОТ АГЕНТА «{who}» по задаче, которую ты передавал:\n{item['text']}\n\n"
                    f"{OWNER_NOM} этот ответ уже получил(а). Просто прими к сведению, ответь одним словом: принято.")
        if item["kind"] == "remind":
            what = "\n".join("- " + t for t in item["texts"])
            return (f"НАПОМИНАНИЕ ПОДОШЛО (его поставил(а) {OWNER_NOM}). Напомни {OWNER_DAT} сейчас одним сообщением:\n" + what +
                    "\n\nПиши живо и тепло, как близкий помощник: обратись по имени, коротко, по-человечески, "
                    "можно одно уместное эмодзи; если есть что-то полезное к делу (ссылка, сумма, срок из памяти) — добавь одной строкой. "
                    "Без слова «Напоминание:» в начале, без списков и заголовков, если пункт один.")
        if item["kind"] == "group":
            return (f"СООБЩЕНИЕ В ЧАТЕ КУРСА (группа, не личка {OWNER_GEN}):\n{item['text']}\n\n"
                    "Ответ уйдёт в группу ответом на это сообщение — начни его с @ника автора из строки «ник автора для отметки» "
                    "(нет ника — по имени без @). Если по правилам чата отвечать не нужно — ответь ровно одним словом: МОЛЧУ")
        if item["kind"] == "room":
            return (f"СООБЩЕНИЕ ИЗ КОМНАТЫ НА СЕРВЕРЕ ({OWNER_NOM} зашёл(а) на сервер командой grok и пишет тебе прямо там): "
                    f"{item['text']}\n\nТвой ответ увидят и в окне сервера, и в Telegram. Если спрашивают, почему ты молчал(а) — "
                    f"сам(а) посмотри журнал своего моста (journalctl -u grok-bridge@{self.agent} -n 80) и свои последние действия, "
                    "назови причину и почини.")
        if item["kind"] == "vika" and item.get("chat") and item["chat"] != self.chat:
            return (f"[Пишет второй человек с полным доступом к тебе (Telegram {item['chat']}), не основной владелец. "
                    f"Отвечай ему так же, как владельцу.]\n{item['text']}")
        if item["kind"] == "schedule":
            agy_note = (
                " Не вызывай встроенный инструмент schedule (таймер держит ход открытым до таймаута и убивается мостом): "
                "для отложенных проверок используй системный at/cron или remind.py."
                if getattr(self, "backend", None) == "agy" else ""
            )
            return (f"ЗАДАЧА ПО РАСПИСАНИЮ #{item.get('id')} (её поставил(а) {OWNER_NOM}): {item['text']}\n\n"
                    f"[Мост: твой обычный ответ уйдёт {OWNER_DAT} в Telegram. Если по условию задачи писать {OWNER_DAT} не нужно "
                    f"(ничего нового, тихая проверка или запрет писать) — ответь ровно одним словом: NO_REPLY.{agy_note}]")
        return item["text"]

    def handle_group(self, msg):
        who = msg.get("from") or {}
        text = msg.get("text") or msg.get("caption") or ""
        if str(who.get("id")) == self.chat:  # the owner talks to students herself; answer her only on @mention
            mention = self.bot_username and f"@{self.bot_username}".lower() in text.lower()
            replied = ((msg.get("reply_to_message") or {}).get("from") or {}).get("username", "") == self.bot_username
            if not (mention or replied):
                return
        prompt = self.to_prompt(msg)
        if not prompt:
            return
        name = " ".join(x for x in (who.get("first_name"), who.get("last_name")) if x) or "без имени"
        nick = f"@{who['username']}" if who.get("username") else "у автора нет ника"
        owner = " (это владелец курса)" if str(who.get("id")) == self.chat else ""
        head = f"[{name}{owner}] [ник автора для отметки: {nick}] [message_id {msg.get('message_id')}]"
        self.enqueue({"kind": "group", "text": head + "\n" + prompt,
                      "chat": str(msg["chat"]["id"]), "reply_to": msg.get("message_id")})

    def note_group(self, msg):
        """A group the bot was added to but is not switched on for (lesson «ИИ-куратор», 26.11): remember its id so
        `grok.py group <agent>` can switch it on without the owner hunting for the number. Nothing is answered there."""
        chat = msg.get("chat") or {}
        if chat.get("type") == "private":
            # 07.12: a stranger wrote in private — remember id+@nick, so the owner can be asked «add @nick» and the id
            # found here (Telegram never gives an id by @nick). Nothing is answered.
            path = os.path.join(self.state_dir, "seen-people.json")
            try:
                seen = json.load(open(path, encoding="utf-8"))
            except (OSError, ValueError):
                seen = {}
            seen[str(chat["id"])] = {"username": chat.get("username", ""), "name": chat.get("first_name", ""),
                                     "at": int(time.time())}
            self._write(path, json.dumps(seen, ensure_ascii=False))
            return
        if chat.get("type") not in ("group", "supergroup"):
            return
        path = os.path.join(self.state_dir, "seen-groups.json")
        try:
            seen = json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError):
            seen = {}
        seen[str(chat["id"])] = {"title": chat.get("title", ""), "at": int(time.time())}
        self._write(path, json.dumps(seen, ensure_ascii=False))

    def handle(self, msg):
        if str(msg.get("chat", {}).get("id")) in getattr(self, "groups", ()):
            return self.handle_group(msg)
        cid = str(msg.get("chat", {}).get("id"))
        if cid not in self.owners:
            self.note_group(msg)
            return  # allowlist: only the owner(s)
        if (msg.get("text") or "").strip() == "/new":
            self._write(self.session_file, "")
            self.send("Начали новый разговор. Прошлую переписку агент больше не тащит, память и правила на месте.", cid)
            return
        prompt = self.to_prompt(msg)
        if not prompt:
            return
        group = msg.get("media_group_id")
        if group:  # an album = several updates; give the agent ONE message with all parts in order
            with self.lock:
                self.albums.setdefault(group, []).append(prompt)
                self.album_chat = getattr(self, "album_chat", {})
                self.album_chat[group] = cid
                old = self.album_timers.pop(group, None)
            if old:
                old.cancel()
            t = threading.Timer(ALBUM_WAIT, self._flush_album, args=(group,))
            self.album_timers[group] = t
            t.start()
            return
        self.enqueue(self.owner_item(prompt, cid))

    def gather(self, first):
        """Owner messages sent one after another become ONE turn (Tatyana 01.12: a photo, then a voice with the task
        2-30 s later — the agent answered the bare photo first). A message with only media and no words waits up to
        MEDIA_WAIT for the task; queued owner messages of the same chat are merged in order."""
        def owner_chat(it):
            if isinstance(it, str):
                return self.chat
            if isinstance(it, dict) and it.get("kind") == "vika":
                return it.get("chat") or self.chat
            return None
        def text(it):
            return it if isinstance(it, str) else it.get("text", "")
        cid = owner_chat(first)
        if cid is None:
            return first
        parts = [text(first)]
        deadline = time.time() + (MEDIA_WAIT if media_only(parts[0]) else 0)
        while True:
            with self.lock:
                while self.queue and self.queue[0] is not None and owner_chat(self.queue[0]) == cid:
                    parts.append(text(self.queue.pop(0)))
                self._save_pending()
            if not media_only("\n".join(parts)) or time.time() >= deadline:
                break
            time.sleep(1)
        if len(parts) == 1:
            return first
        merged = "[несколько сообщений подряд — это одна задача, отвечай на всё вместе]\n" + "\n\n".join(parts)
        return merged if cid == self.chat else {"kind": "vika", "text": merged, "chat": cid}

    def owner_item(self, prompt, cid):
        """The main owner's message stays a plain string (as before); another owner's carries its chat."""
        return prompt if cid == self.chat else {"kind": "vika", "text": prompt, "chat": cid}

    def _flush_album(self, group):
        with self.lock:
            parts = self.albums.pop(group, [])
            self.album_timers.pop(group, None)
            cid = getattr(self, "album_chat", {}).pop(group, self.chat)
        if parts:
            self.enqueue(self.owner_item(f"[альбом: {len(parts)} файлов, по порядку]\n" + "\n".join(parts), cid))

    def arm_screen_look(self, prompt):
        """Show «Печатает…» the moment bare screenshots arrive, before the wait for a caption (Vika 10.12).

        A photo with no words still waits up to MEDIA_WAIT so a voice that follows stays one turn.
        That wait used to be completely silent, so it looked like the screenshots were ignored.
        """
        if isinstance(prompt, dict) and prompt.get("kind") not in ("vika",):
            return None, None
        text = prompt if isinstance(prompt, str) else prompt.get("text", "")
        if not media_only(text):
            return None, None
        chat = prompt.get("chat") if isinstance(prompt, dict) else None
        stop = threading.Event()
        threading.Thread(target=self.typing_loop, args=(stop, chat), daemon=True).start()
        return stop, self.status_bubble(chat)

    def enqueue(self, prompt):
        if is_bg_schedule(prompt):
            with self.lock:
                self.bg_queue.append(prompt)
            self._save_pending()
            self.bg_wake.set()
            return
        with self.lock:
            if is_owner_item(prompt):
                # Vika 16.12: owner messages always jump ahead of queued non-owner items (handoff/report/group/remind)
                idx = 0
                while idx < len(self.queue) and (self.queue[idx] is None or is_owner_item(self.queue[idx])):
                    idx += 1
                self.queue.insert(idx, prompt)
            else:
                self.queue.append(prompt)
            # The item being answered is already out of the queue, so the first follow-up has len == 1
            # and used to get no «Принял» at all (Vika 10.12: screenshots while a turn is running).
            busy = len(self.queue) > 1 or getattr(self, "answering", False)
        self._save_pending()
        self.wake.set()
        if busy and is_owner_item(prompt):  # owners' own messages only
            self.send("Принял, отвечу после текущего ответа.", prompt.get("chat") if isinstance(prompt, dict) else None)

    def warmup(self):
        """Load the agent and its rules once at start, so the first real message is not slow."""
        try:
            self.ask("Служебная проверка связи от моста, ответь одним словом: готов")
        except Exception as e:
            print("warmup failed:", e, file=sys.stderr, flush=True)

    def fire_reminders(self):
        """Due reminders go to the agent as ONE turn, so it writes them warmly in its own voice (Vika 25.11)."""
        import remind
        due = remind.due(self.agent)
        if not due:
            return
        for it in due:
            remind.mark_done(self.agent, it["id"])
        self.enqueue({"kind": "remind", "texts": [it["text"] for it in due]})

    def plain_reminder(self, item):
        """Fallback when the agent can't answer (limit, crash): the reminder must still arrive."""
        return "\n".join("Напоминание: " + t for t in item["texts"])

    def reminder_loop(self):
        """Deliver reminders the agent scheduled with remind.py (the bridge writes first, the agent can't)."""
        import remind
        agent = self.agent
        last_minute = None
        while True:
            try:
                self.fire_reminders()
                for it in tasks.take_inbox(agent):  # tasks handed over by other agents / their reports
                    self.enqueue(it)
                now = time.time()
                minute = int(now // 60)
                if minute != last_minute:  # schedules fire once per matching minute
                    last_minute = minute
                    utc = __import__("datetime").datetime.fromtimestamp(minute * 60, __import__("datetime").timezone.utc)
                    for it in tasks.due_schedules(agent, utc):
                        self.enqueue({"kind": "schedule", "id": it["id"], "text": it["text"]})
            except Exception as e:
                print("reminder loop:", e, file=sys.stderr, flush=True)
            time.sleep(5)

    # --- pending queue survives restarts (24.11: a restart mid-answer lost Vika's question) ---
    def _pending_path(self):
        return os.path.join(self.state_dir, "pending.json")

    def _save_pending(self):
        lock = getattr(self, "_pending_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            items = ([self.current] if getattr(self, "current", None) else []) + [q for q in list(self.queue) if q]
            bg = ([self.bg_current] if getattr(self, "bg_current", None) else []) + [q for q in list(getattr(self, "bg_queue", ())) if q]
            self._write(self._pending_path(), json.dumps(items + bg, ensure_ascii=False))
        finally:
            if lock is not None:
                lock.release()

    def _load_pending(self):
        try:
            with open(self._pending_path(), encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return []

    def run(self):
        self.live("▶️ Агент запущен и ждёт сообщений")
        threading.Thread(target=self.reminder_loop, daemon=True).start()
        loaded = self._load_pending()
        with self.lock:
            self.queue.append(None)  # warmup marker, handled by the worker before real messages
            for it in loaded:
                if is_bg_schedule(it):
                    self.bg_queue.append(it)
                else:
                    self.queue.append(it)
        self.wake.set()
        if self.bg_queue:
            self.bg_wake.set()
        threading.Thread(target=self.worker, daemon=True).start()
        threading.Thread(target=self.bg_worker, daemon=True).start()
        offset = int(self._read(self.offset_file) or 0)
        backoff = 5
        while True:
            try:
                upd = tg(self.token, "getUpdates", offset=offset, timeout=50)["result"]
                backoff = 5
            except urllib.error.HTTPError as e:
                # 429: hammering every few seconds keeps the flood penalty alive — honour
                # retry_after and back off exponentially (Stepan's 15.5h ban, 13.10).
                wait = backoff
                try:
                    wait = max(wait, json.load(e).get("parameters", {}).get("retry_after", 0))
                except Exception:
                    pass
                print(f"poll failed: HTTP {e.code}, sleeping {wait}s", file=sys.stderr, flush=True)
                time.sleep(wait)
                backoff = min(backoff * 2, 300)
                continue
            except Exception as e:
                print("poll failed:", e, file=sys.stderr, flush=True)
                time.sleep(5)
                continue
            for u in upd:
                offset = u["update_id"] + 1
                self._write(self.offset_file, str(offset))
                if "message" in u:
                    try:
                        self.handle(u["message"])
                    except Exception as e:
                        print("handle failed:", e, file=sys.stderr, flush=True)
                        if str(u["message"].get("chat", {}).get("id")) in self.owners:
                            self.enqueue(f"[сообщение {OWNER_GEN} не удалось обработать ({e}). Скажи {OWNER_DAT}, что оно не дошло, и попроси прислать ещё раз]")


def is_owner_item(prompt):
    return prompt is not None and (not isinstance(prompt, dict) or prompt.get("kind") == "vika")


def is_bg_schedule(prompt):
    return isinstance(prompt, dict) and prompt.get("kind") == "schedule"


LIVE_KIND = {"vika": "Сообщение из Telegram", "room": "Сообщение из комнаты", "group": "Сообщение в чате курса",
             "schedule": "Задача по расписанию", "remind": "Напоминание", "handoff": "Задача от другого агента",
             "report": "Отчёт другого агента"}


def item_text(item):
    if item.get("kind") == "remind":
        return "; ".join(item.get("texts", []))
    return item.get("text", "")


def short(text, n):
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[:n - 1] + "…"


SILENCE = ("МОЛЧУ", "NO_REPLY", "NOREPLY")
_SILENCE_ALT = "|".join(SILENCE)
SILENCE_RE = re.compile(rf"^(?:[\s.!…\"'`«»*_]*(?:{_SILENCE_ALT})[\s.!…\"'`«»*_]*)+$", re.I)
TRAILING_SILENCE_RE = re.compile(rf"(?:\r?\n[\s.!…\"'`«»*_]*(?:{_SILENCE_ALT})[\s.!…\"'`«»*_]*)+$", re.I)
LEADING_SILENCE_RE = re.compile(rf"^(?:[\s.!…\"'`«»*_]*(?:{_SILENCE_ALT})[\s.!…\"'`«»*_]*\r?\n)+", re.I)
SCHEDULE_FILLER = {
    "готово", "нового нет", "ничего нового", "ок", "ok", "выполнено", "принято",
    "проверено", "проверено, нового нет", "проверено. нового нет", "пусто",
    "без изменений", "изменений нет", "всё чисто", "все чисто", "сделано",
}
SCHEDULE_NEVER_SEND = re.compile(r"ничего\s+не\s+пиши\s+ни\s+в\s+каком\s+случае", re.I)
ERROR_PREFIXES = ("Ошибка агента:", "Сбой моста:", "Агент думал", "Кончился недельный лимит", "Лимит подписки")


def _clean_short(answer):
    return re.sub(r"\s+", " ", (answer or "").strip().strip(".!…\"'`«»*_")).strip()


def is_silence(answer):
    """Curator in the group or silent scheduled task: agent stays silent — send nothing.
    15.12 Vika: agy can wake up inside the same turn when a background task finishes and emit
    NO_REPLY twice («NO_REPLY\\n\\nNO_REPLY»). Any sequence of silence tokens is silence.
    19.12 Vika («что за МО?»): agy content filter can abort a turn mid-token («МО») and retry
    with «МОЛЧУ», producing «МО\\n\\nМОЛЧУ». Leading uppercase prefixes before a full silence token
    are treated as silence so aborted fragments never leak into Telegram."""
    if SILENCE_RE.match(answer or ""):
        return True
    lines = [_clean_short(ln) for ln in (answer or "").splitlines() if _clean_short(ln)]
    if len(lines) >= 2 and SILENCE_RE.match(lines[-1]):
        return all(
            any(tok.startswith(ln) for tok in SILENCE) or bool(SILENCE_RE.match(ln))
            for ln in lines[:-1]
        )
    return False


def strip_trailing_silence(answer):
    """Strip standalone silence lines prepended or appended around a real answer across background-task wakeups."""
    s = LEADING_SILENCE_RE.sub("", answer or "").lstrip()
    return TRAILING_SILENCE_RE.sub("", s).rstrip()


def is_schedule_silence(item, answer):
    """14.12 Vika: background scheduled tasks must never send bare filler («Готово.», «Нового нет.»)
    or output from unconditionally silent jobs into her Telegram chat."""
    if not isinstance(item, dict) or item.get("kind") != "schedule":
        return False
    a = (answer or "").strip()
    if not a:
        return True
    if _clean_short(a).lower() in SCHEDULE_FILLER:
        return True
    if not a.startswith(ERROR_PREFIXES) and SCHEDULE_NEVER_SEND.search(item.get("text") or ""):
        return True
    return False


def load_env(path):
    env = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":  # KEY="a|b" — same as bash/systemd (26.11)
                v = v[1:-1]
            env[k] = v
    return env


if __name__ == "__main__":
    _env = load_env(sys.argv[1])
    if _env.get("OWNER_FORMS"):
        OWNER_NOM, OWNER_GEN, OWNER_DAT = parse_owner_forms(_env["OWNER_FORMS"])
    if _env.get("AGY_BIN"):
        AGY_BIN = resolve_agy_bin(_env["AGY_BIN"])
    if _env.get("TURN_TIMEOUT", "").isdigit():  # per-agent limit in its env file, e.g. 3600 for a montage agent
        TIMEOUT = int(_env["TURN_TIMEOUT"])
    Bridge(_env).run()
