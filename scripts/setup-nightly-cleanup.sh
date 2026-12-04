#!/usr/bin/env bash
# setup-nightly-cleanup.sh — ставит ночную чистку сервера (nightly-cleanup.sh) на каждую ночь в 4:00
# по времени сервера. Повторный запуск безопасен: просто обновит программу и расписание.
#
#   bash setup-nightly-cleanup.sh
# или одной командой прямо с GitHub (сама скачает nightly-cleanup.sh):
#   curl -fsSL https://raw.githubusercontent.com/rubisvika123-png/ai-victoriarubis/main/scripts/setup-nightly-cleanup.sh | bash
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" 2>/dev/null && pwd || echo /nonexistent)"
RAW="${RAW:-https://raw.githubusercontent.com/rubisvika123-png/ai-victoriarubis/main/scripts}"
BIN="${BIN:-/usr/local/bin/nightly-cleanup.sh}"
UNIT_DIR="${UNIT_DIR:-/etc/systemd/system}"
NO_SYSTEMCTL="${NO_SYSTEMCTL:-0}"   # tests only

SRC="$HERE/nightly-cleanup.sh"
if [ ! -f "$SRC" ]; then   # run via curl | bash — fetch the cleaner itself
  SRC="$(mktemp)"; trap 'rm -f "$SRC"' EXIT
  curl -fsSL "$RAW/nightly-cleanup.sh" -o "$SRC" || { echo "Не скачалась программа чистки с GitHub — проверь интернет на сервере"; exit 1; }
fi
bash -n "$SRC" || { echo "Программа чистки повреждена — не ставлю"; exit 1; }
install -m 755 "$SRC" "$BIN"

cat > "$UNIT_DIR/nightly-cleanup.service" <<UNIT
[Unit]
Description=Ночная чистка сервера: временные файлы, старые фото/видео из Telegram, черновики монтажа

[Service]
Type=oneshot
ExecStart=/bin/bash $BIN
Nice=19
IOSchedulingClass=idle
UNIT

cat > "$UNIT_DIR/nightly-cleanup.timer" <<UNIT
[Unit]
Description=Ночная чистка сервера каждый день в 4:00

[Timer]
OnCalendar=*-*-* 04:00:00
RandomizedDelaySec=15min
Persistent=true

[Install]
WantedBy=timers.target
UNIT

if [ "$NO_SYSTEMCTL" != 1 ]; then
  systemctl daemon-reload
  systemctl enable --now nightly-cleanup.timer >/dev/null
  systemctl is-enabled nightly-cleanup.timer >/dev/null || { echo "Расписание чистки не включилось: systemctl status nightly-cleanup.timer"; exit 1; }
fi

echo "Ночная чистка поставлена: каждый день в 4:00 по времени сервера."
echo "Что она убрала бы прямо сейчас (ничего не удалено):"
bash "$BIN" --dry-run | tail -n 15
echo "Журнал чистки: /var/log/nightly-cleanup.log"
