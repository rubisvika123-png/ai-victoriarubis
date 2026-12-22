#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────
# start.sh — запуск твоего личного AI-агента.
#
# Что делает: берёт настройки из secrets/channel.env и поднимает
# Claude Code с подключённым мостом в Telegram. Пока это окно
# открыто — агент «бодрствует» и отвечает тебе в Telegram.
# Закрыл окно — агент «уснул».
#
# Запуск:  ./start.sh
# ─────────────────────────────────────────────────────────────
set -euo pipefail

# Движок моста запускается командой `bun` (обычно ~/.bun/bin), а сам Claude
# Code при самообновлении переезжает в ~/.local/bin. Добавим обе папки в PATH
# на случай, если оболочка их не подхватила: иначе после обновления Claude
# запуск падает с «claude: No such file or directory», а мост не находится
# и агент не свяжется с Telegram.
export PATH="$HOME/.local/bin:$HOME/.bun/bin:$PATH"

# Папка, где лежит этот скрипт — это корень репозитория.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ENV_FILE="$ROOT/secrets/channel.env"
PLUGIN_DIR="$ROOT/dashi-plugin-claude-code/plugin"

# 0. Храним историю разговоров 3 месяца, а не 30 дней: если агента когда-нибудь
#    переносить на GPT, его рецепты собираются из этой истории (Вика 15.11.2026).
python3 "$ROOT/scripts/keep-history.py" 2>/dev/null || true

# 1. Настройки на месте?
if [ ! -f "$ENV_FILE" ]; then
  echo "Не нашёл secrets/channel.env."
  echo "Сделай так:"
  echo "  1) cp secrets/channel.env.example secrets/channel.env"
  echo "  2) впиши в channel.env токен бота и свой Telegram ID"
  echo "  3) запусти ./start.sh ещё раз"
  exit 1
fi

# 2. bun установлен?
if ! command -v bun >/dev/null 2>&1; then
  echo "Не нашёл bun (движок моста)."
  echo "Поставь один раз:  curl -fsSL https://bun.sh/install | bash"
  echo "Затем закрой и открой терминал и запусти ./start.sh снова."
  exit 1
fi

# 3. Зависимости движка поставлены?
if [ ! -d "$PLUGIN_DIR/node_modules" ]; then
  echo "Не установлены зависимости движка."
  echo "Выполни один раз:"
  echo "  cd dashi-plugin-claude-code/plugin && bun install && cd ../.."
  echo "Потом запусти ./start.sh снова."
  exit 1
fi

# 4. Загружаем настройки из channel.env в окружение.
echo "Загружаю настройки из secrets/channel.env ..."
set -a
# shellcheck disable=SC1090
. "$ENV_FILE"
set +a

# 4.5. Некоторые сборки Claude Code не передают переменные окружения в
#      MCP-сервер моста, который они сами запускают (известное поведение,
#      у движка уже есть запасной способ — читать secrets/channel.env из
#      папки TELEGRAM_STATE_DIR). Копируем туда настройки на каждый запуск,
#      чтобы агент нашёл токен даже если прямая передача не сработает —
#      без этого мост в таком случае падает молча, а сообщения в Telegram
#      просто никем не читаются.
STATE_DIR_VAL="${TELEGRAM_STATE_DIR:-$HOME/.claude/channels/dashi-telegram-canary}"
case "$STATE_DIR_VAL" in
  /*) STATE_DIR_ABS="$STATE_DIR_VAL" ;;
  *)  STATE_DIR_ABS="$PLUGIN_DIR/$STATE_DIR_VAL" ;;
esac
mkdir -p "$STATE_DIR_ABS"
cp "$ENV_FILE" "$STATE_DIR_ABS/.env"
chmod 600 "$STATE_DIR_ABS/.env"

# 5. Запуск. Заходим в папку движка, чтобы Claude Code нашёл его настройки
#    моста (dashi-channel), а личность агента (CLAUDE.md) подхватил из корня
#    репозитория, поднявшись по дереву папок вверх.
echo "Запускаю агента... (выйти из чата с агентом — команда /exit)"
echo "Теперь напиши своему боту в Telegram — он ответит."
cd "$PLUGIN_DIR"
# Mods from the course skills (~/rubis-agent-skills): limit warning ahead of time and
# stuck-message unstick. Only the ones that are installed are loaded.
MODS=""
for m in "$HOME/rubis-agent-skills/mods/limit-warn" "$HOME/rubis-agent-skills/mods/unstick"; do
  [ -d "$m" ] && MODS="${MODS:+$MODS:}$m"
done
[ -n "$MODS" ] && export CLAUDE_CODE_PLUGIN_DIRS="$MODS"
# One-shot: a restart for an update keeps the conversation (the update command sets it).
CONT=()
if [ -f "$PLUGIN_DIR/state/continue-once" ]; then rm -f "$PLUGIN_DIR/state/continue-once"; CONT=(--continue); fi
# Model (Vika 22.12.2026): every agent on Opus 5.6, the personal assistant
# (folder name contains "assistant") on Sonnet 5.6. AGENT_MODEL overrides.
case "$(basename "$ROOT")" in
  *assistant*) MODEL_DEFAULT=claude-sonnet-5-6 ;;
  *) MODEL_DEFAULT=claude-opus-5-6 ;;
esac
MODEL="${AGENT_MODEL:-$MODEL_DEFAULT}"
exec env IS_SANDBOX=1 CLAUDE_CODE_DISABLE_ACCOUNT_DIALOG=1 claude "${CONT[@]}" \
  --dangerously-skip-permissions \
  --model "$MODEL" \
  --dangerously-load-development-channels server:dashi-channel
