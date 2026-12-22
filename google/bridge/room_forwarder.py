#!/usr/bin/env python3
"""Keep the old tmux «room» of a Claude agent alive after its move to Grok (25.11, Denis's emergency move).

Many cron scripts wake the Claude agent by typing into its room: `tmux send-keys -t ROOM -l "ЗАДАЧА…"` + Enter.
On Grok there is no room, so those tasks would vanish silently. Run this in a tmux session with the SAME name:
every line typed into it becomes a scheduled task in the bridge queue of the Grok agent.

  tmux new-session -d -s coder-denis "python3 room_forwarder.py denis"
"""
import json, os, sys, termios

STATE_ROOT = os.environ.get("GROK_BRIDGE_DIR", os.path.dirname(os.path.abspath(__file__)))


def forward(agent, line, root=STATE_ROOT):
    text = line.strip()
    if not text:
        return False
    path = os.path.join(root, f"state-{agent}", "inbox.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"kind": "schedule", "id": "комната", "text": text}, ensure_ascii=False) + "\n")
    return True


def read_lines(fd):
    """Yield arbitrarily long lines from fd without canonical TTY 4095-byte truncation or UTF-8 crash."""
    old_tty = None
    try:
        if os.isatty(fd):
            old_tty = termios.tcgetattr(fd)
            raw = list(old_tty)
            raw[3] &= ~(termios.ICANON | termios.ECHO)
            raw[6][termios.VMIN] = 1
            raw[6][termios.VTIME] = 0
            termios.tcsetattr(fd, termios.TCSANOW, raw)
    except termios.error:
        old_tty = None
    buf = bytearray()
    try:
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)
            while True:
                idx_r = buf.find(b"\r")
                idx_n = buf.find(b"\n")
                if idx_r == -1 and idx_n == -1:
                    break
                idx = idx_r if idx_n == -1 else (idx_n if idx_r == -1 else min(idx_r, idx_n))
                raw_line = bytes(buf[:idx])
                del buf[: idx + 1]
                yield raw_line.decode("utf-8", errors="replace")
        if buf:
            yield bytes(buf).decode("utf-8", errors="replace")
    finally:
        if old_tty is not None:
            try:
                termios.tcsetattr(fd, termios.TCSANOW, old_tty)
            except termios.error:
                pass


def main(agent):
    print(f"Комната агента {agent}: всё, что сюда печатают, уходит ему через мост.", flush=True)
    for line in read_lines(sys.stdin.fileno()):
        try:
            if forward(agent, line):
                print("→ передано", flush=True)
        except Exception as e:
            print(f"! ошибка пересылки: {e}", flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
