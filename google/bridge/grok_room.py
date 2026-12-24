#!/usr/bin/env python3
"""`grok <имя>` — комната Grok-агента на сервере (Вика 30.11: «должно быть как на Клоде»).

У Claude-агента есть комната tmux: зашёл и видишь, что он делает, и можешь написать ему прямо там.
У Grok-агента комнаты нет — он работает в фоне через мост. Эта команда даёт то же самое:
  1) если агент стоит — сама запускает его заново;
  2) показывает, что агент делал последним и занят ли он сейчас (мост пишет это в state-<имя>/live.log);
  3) дальше показывает его действия вживую;
  4) всё, что напечатаешь и отправишь Enter, уходит агенту; ответ появляется здесь и в Telegram.
Выйти — закрыть окно.
"""
import json
import os
import subprocess
import sys
import threading
import time

BASE = os.environ.get("GROK_BRIDGE_DIR", os.path.dirname(os.path.abspath(__file__)))
SVC = os.environ.get("GROK_UNIT", "grok-bridge")
ROOM_NAME = os.environ.get("GROK_ROOM_NAME", "grok")
ENGINE_LABEL = os.environ.get("GROK_ENGINE_LABEL", "Grok")
SHOW = 20  # lines of history shown on entry


def agents(base=BASE):
    """Agents installed on this server: a <name>.env next to the bridge."""
    return sorted(f[:-4] for f in os.listdir(base) if f.endswith(".env") and not f.startswith("."))


def log_path(name, base=BASE):
    return os.path.join(base, f"state-{name}", "live.log")


def tail(path, n=SHOW):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().splitlines()[-n:]
    except OSError:
        return []


def busy_since(lines):
    """Time of the task the agent is on right now, or None if it is free.
    A turn starts with «📩», ends with «✅»; «▶️» = the bridge (re)started and waits."""
    for line in reversed(lines):
        body = line[9:] if len(line) > 9 and line[2] == ":" else ""
        if body.startswith(("✅", "▶️")):
            return None
        if body.startswith("📩"):
            return line[:8]
    return None


def forward(name, text, base=BASE):
    text = text.strip()
    if not text:
        return False
    path = os.path.join(base, f"state-{name}", "inbox.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "room", "text": text}, ensure_ascii=False) + "\n")
    return True


def is_active(name):
    return subprocess.run(["systemctl", "is-active", "--quiet", f"{SVC}@{name}"]).returncode == 0


def follow(path, start):
    pos = start
    while True:
        try:
            size = os.path.getsize(path)
            if size < pos:  # rotated
                pos = 0
            if size > pos:
                with open(path, encoding="utf-8") as f:
                    f.seek(pos)
                    chunk = f.read()
                    pos = f.tell()
                sys.stdout.write(chunk)
                sys.stdout.flush()
        except OSError:
            pass
        time.sleep(1)


def main(argv):
    names = agents()
    if not names:
        print(f"На этом сервере нет {ENGINE_LABEL}-агентов.")
        return 1
    if not argv:
        if len(names) == 1:
            argv = names
        else:
            print("Агенты на этом сервере:")
            for n in names:
                print(f"  {n} — {'работает' if is_active(n) else 'СТОИТ'}")
            print(f"\nЗайти к агенту: {ROOM_NAME} ИМЯ, например: {ROOM_NAME} " + names[0])
            return 0
    name = argv[0]
    if name not in names:
        print(f"Агента «{name}» на этом сервере нет. Есть: {', '.join(names)}")
        return 1

    print(f"КОМНАТА АГЕНТА {name}")
    if not is_active(name):
        print("Агент стоял — запускаю его заново…")
        subprocess.run(["systemctl", "restart", f"{SVC}@{name}"])
        time.sleep(3)
        print("Агент снова работает." if is_active(name) else
              "Агент не запустился. Сделай скрин этого окна и пришли в чат курса.")
    path = log_path(name)
    lines = tail(path)
    print("\nЧто агент делал последним:")
    print("\n".join(lines) if lines else "  (пока пусто — агент ещё ничего не делал)")
    since = busy_since(lines)
    print("\nСЕЙЧАС: " + (f"занят задачей с {since}, новые действия появятся ниже." if since else "свободен, ждёт сообщений."))
    print("Напиши сюда сообщение агенту и нажми Enter — ответ появится здесь и в Telegram. Выйти — закрой окно.\n")
    start = os.path.getsize(path) if os.path.exists(path) else 0
    threading.Thread(target=follow, args=(path, start), daemon=True).start()
    for line in sys.stdin:
        if forward(name, line):
            busy = busy_since(tail(path))
            print("→ передал агенту." + (" Он сейчас занят и ответит, когда закончит." if busy else ""), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
