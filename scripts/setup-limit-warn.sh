#!/usr/bin/env bash
# setup-limit-warn.sh — ставит предупреждение о лимите заранее для агентов на Grok и на GPT (limit-warn.py):
# раз в полчаса смотрит, сколько лимита подписки потрачено, и при 80% техспец один раз пишет владельцу.
# Повторный запуск безопасен: просто обновит программу и расписание.
#
#   bash setup-limit-warn.sh
# или одной командой прямо с GitHub:
#   curl -fsSL https://raw.githubusercontent.com/rubisvika123-png/ai-victoriarubis/main/scripts/setup-limit-warn.sh | bash
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo /nonexistent)"
RAW="${RAW:-https://raw.githubusercontent.com/rubisvika123-png/ai-victoriarubis/main/scripts}"
BIN="${BIN:-/usr/local/bin/limit-warn.py}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
NO_SYSTEMCTL="${NO_SYSTEMCTL:-0}"   # tests only

SRC="$HERE/limit-warn.py"
if [ ! -f "$SRC" ]; then   # run via curl | bash — fetch the program itself
  SRC="$(mktemp)"; trap 'rm -f "$SRC"' EXIT
  curl -fsSL "$RAW/limit-warn.py" -o "$SRC" || { echo "Не скачалась программа с GitHub — проверь интернет на сервере"; exit 1; }
fi
python3 -m py_compile "$SRC" || { echo "Программа повреждена — не ставлю"; exit 1; }
install -m 755 "$SRC" "$BIN"

cat > "$UNIT_DIR/limit-warn.service" <<UNIT
[Unit]
Description=Предупреждение о лимите подписки (Grok / ChatGPT) заранее

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $BIN
UNIT

cat > "$UNIT_DIR/limit-warn.timer" <<UNIT
[Unit]
Description=Проверка лимита подписки раз в полчаса

[Timer]
OnBootSec=5min
OnUnitActiveSec=30min
Persistent=true

[Install]
WantedBy=timers.target
UNIT

if [ "$NO_SYSTEMCTL" != 1 ]; then
  systemctl daemon-reload
  systemctl enable --now limit-warn.timer >/dev/null
  systemctl is-enabled limit-warn.timer >/dev/null || { echo "Расписание не включилось: systemctl status limit-warn.timer"; exit 1; }
fi

echo "Предупреждение о лимите поставлено: проверка раз в полчаса, при 80% придёт одно сообщение в Telegram."
echo "Сейчас потрачено:"
python3 "$BIN" --status || true
