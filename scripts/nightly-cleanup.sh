#!/usr/bin/env bash
# nightly-cleanup.sh — ночная чистка сервера с агентами (курс, 04.12.2026).
#
# Зачем: у учеников диск забивался мусором — черновики роликов, временные файлы монтажа,
# фото/голосовые/видео из Telegram, служебные журналы. Один ученик за сутки набрал
# 191 копию одного ролика (17 ГБ) и остановил всех агентов. Чистка работает для всех
# трёх путей курса: агенты на Claude, на GPT (Hermes) и на Grok.
#
# Что удаляет (только мусор, только старое):
#   1. Временные файлы в /tmp и /var/tmp старше TMP_DAYS (2) дней.
#   2. Фото, голосовые и видео, пришедшие агентам в Telegram (документы остаются), старше MEDIA_DAYS (14)
#      дней: inbox/outbox моста Claude, inbox мостов Grok, медиа-кэш Hermes.
#   3. Черновики монтажа старше MEDIA_DAYS дней в рабочих папках монтажа (не готовые ролики).
#   4. Служебный журнал системы — до JOURNAL_MAX (200M).
#   5. Только если свободно меньше LOW_PCT (15) %: кэши скачанных программ (pip, npm, uv, pnpm,
#      apt) и неиспользуемые образы docker — всё это скачивается заново само.
# Чего НЕ трогает никогда: папки агентов, их память, навыки, настройки, сессии, готовые
# ролики и установленные программы.
# Если после чистки свободно меньше MIN_FREE_GB (5) ГБ — сообщение владельцу в Telegram
# от бота техспеца.
#
#   bash nightly-cleanup.sh            # чистка
#   bash nightly-cleanup.sh --dry-run  # только показать, что было бы удалено
set -uo pipefail

DRY=0; [ "${1:-}" = "--dry-run" ] && DRY=1
R="${CLEAN_ROOT:-}"                 # префикс для тестов; на сервере пустой
TMP_DAYS="${TMP_DAYS:-2}"
MEDIA_DAYS="${MEDIA_DAYS:-14}"
JOURNAL_MAX="${JOURNAL_MAX:-200M}"
LOW_PCT="${LOW_PCT:-15}"
MIN_FREE_GB="${MIN_FREE_GB:-5}"
LOG="${LOG:-$R/var/log/nightly-cleanup.log}"
# only pictures, sound and video — documents (pdf, docx, tables) the owner sent are kept: agents may still use them
MEDIA='.*\.\(jpg\|jpeg\|png\|webp\|gif\|heic\|mp4\|mov\|mkv\|webm\|avi\|wav\|mp3\|m4a\|oga\|ogg\|opus\|aac\|flac\)$'

mkdir -p "$(dirname "$LOG")" 2>/dev/null
log() { echo "[$(date '+%F %T')] $*" >> "$LOG"; [ -t 1 ] && echo "$*"; return 0; }

freed=0
# remove the files find(1) prints; counts bytes; honours --dry-run
sweep() {
  local label="$1"; shift
  local n=0 bytes=0 f s
  while IFS= read -r -d '' f; do
    s=$(stat -c %s "$f" 2>/dev/null || echo 0)
    if [ "$DRY" = 1 ]; then echo "  удалил бы: $f"; else rm -f -- "$f" 2>/dev/null || continue; fi
    n=$((n + 1)); bytes=$((bytes + s))
  done < <(find "$@" -print0 2>/dev/null)
  freed=$((freed + bytes))
  [ "$n" -gt 0 ] && log "$label: $n файлов, $((bytes / 1048576)) МБ"
  return 0
}

existing() { local d; for d in "$@"; do [ -d "$d" ] && printf '%s\n' "$d"; done; return 0; }

# 1. temp files — not sockets, not systemd private dirs, not tmux
for t in "$R/tmp" "$R/var/tmp"; do
  [ -d "$t" ] || continue
  sweep "временные файлы ${t#$R}" "$t" -xdev -mindepth 1 -type f -mtime +"$TMP_DAYS" \
    ! -path "$t/systemd-private-*" ! -path "$t/tmux-*" ! -path "$t/.X11-unix/*" ! -path "$t/snap-private-tmp/*"
  [ "$DRY" = 1 ] || find "$t" -xdev -mindepth 1 -type d -empty -mtime +"$TMP_DAYS" \
    ! -path "$t/systemd-private-*" ! -path "$t/tmux-*" ! -path "$t/.X11-unix" ! -path "$t/snap-private-tmp" -delete 2>/dev/null
done

# 2. media that came in or went out through Telegram
mapfile -t TG < <(
  existing "$R"/root/*/dashi-plugin-claude-code/plugin/state/telegram/inbox \
           "$R"/root/*/dashi-plugin-claude-code/plugin/state/telegram/outbox \
           "$R"/home/*/*/dashi-plugin-claude-code/plugin/state/telegram/inbox \
           "$R"/home/*/*/dashi-plugin-claude-code/plugin/state/telegram/outbox \
           "$R"/root/grok-bridge/state-*/inbox
  for c in "$R/root/.hermes" "$R"/root/.hermes/profiles/*; do
    existing "$c/cache/images" "$c/cache/audio" "$c/cache/videos" \
             "$c/cache/screenshots" "$c/cache/vision" "$c/cache/scratch"
  done
)
for d in "${TG[@]}"; do
  sweep "фото, голосовые и видео из Telegram ${d#$R}" "$d" -xdev -type f -iregex "$MEDIA" -mtime +"$MEDIA_DAYS"
done

# 3. montage drafts (work/tmp folders only — finished reels stay where they are)
mapfile -t DRAFTS < <(existing "$R/root/montage-work/tmp" "$R"/root/*/montage-work/tmp)
for d in "${DRAFTS[@]}"; do
  sweep "черновики монтажа ${d#$R}" "$d" -xdev -type f -iregex "$MEDIA" -mtime +"$MEDIA_DAYS"
done

# 4. system journal
if [ -z "$R" ] && command -v journalctl >/dev/null; then
  if [ "$DRY" = 1 ]; then echo "  сжал бы журнал системы до $JOURNAL_MAX"
  else journalctl --vacuum-size="$JOURNAL_MAX" >/dev/null 2>&1 && log "журнал системы: не больше $JOURNAL_MAX"; fi
fi

free_pct() { df -P "${R:-/}" | awk 'NR==2 {gsub("%","",$5); print 100 - $5}'; }
free_gb() { df -Pk "${R:-/}" | awk 'NR==2 {printf "%d", $4 / 1048576}'; }

# 5. re-downloadable caches — only when space is really short
if [ "$(free_pct)" -lt "$LOW_PCT" ] && [ -z "$R" ]; then
  log "свободно меньше $LOW_PCT% — чищу кэши скачанных программ"
  if [ "$DRY" = 1 ]; then echo "  почистил бы кэши pip, npm, uv, pnpm, apt и неиспользуемые образы docker"
  else
    command -v pip3 >/dev/null && pip3 cache purge >/dev/null 2>&1
    command -v npm >/dev/null && npm cache clean --force >/dev/null 2>&1
    command -v uv >/dev/null && uv cache prune >/dev/null 2>&1
    command -v pnpm >/dev/null && pnpm store prune >/dev/null 2>&1
    command -v apt-get >/dev/null && apt-get clean >/dev/null 2>&1
    command -v docker >/dev/null && docker image prune -f >/dev/null 2>&1
  fi
fi

log "итог: освобождено $((freed / 1048576)) МБ, свободно $(free_gb) ГБ ($(free_pct)%)"
[ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt 2000 ] && tail -n 1000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"

# 6. still short of space → tell the owner from the techspec's bot
read_kv() { grep -m1 "^$2=" "$1" 2>/dev/null | cut -d= -f2- | tr -d "\"' " | cut -d, -f1; }
notify() {
  local token="" chat="" f
  for f in "$R/root/grok-bridge/techspec.env" "$R"/root/grok-bridge/*.env; do
    [ -f "$f" ] || continue
    token=$(read_kv "$f" TELEGRAM_BOT_TOKEN); chat=$(read_kv "$f" ALLOWED_CHAT)
    [ -n "$token" ] && [ -n "$chat" ] && break
  done
  if [ -z "$token" ] || [ -z "$chat" ]; then
    f="$R/root/.hermes/.env"
    token=$(read_kv "$f" TELEGRAM_BOT_TOKEN); chat=$(read_kv "$f" TELEGRAM_ALLOWED_USERS)
  fi
  if [ -z "$token" ] || [ -z "$chat" ]; then
    for f in "$R"/root/*/secrets/channel.env; do
      [ -f "$f" ] || continue
      token=$(read_kv "$f" TELEGRAM_BOT_TOKEN); chat=$(read_kv "$f" TELEGRAM_ALLOWED_USER_IDS)
      [ -n "$token" ] && [ -n "$chat" ] && break
    done
  fi
  [ -n "$token" ] && [ -n "$chat" ] || { log "некому написать: не нашёл бота техспеца"; return 0; }
  if [ "$DRY" = 1 ]; then echo "  написал бы владельцу (чат $chat): $1"; return 0; fi
  curl -s -m 20 "https://api.telegram.org/bot$token/sendMessage" --data-urlencode "chat_id=$chat" \
    --data-urlencode "text=$1" >/dev/null 2>&1 && log "написал владельцу в Telegram"
}
if [ "$(free_gb)" -lt "$MIN_FREE_GB" ]; then
  notify "Ночная чистка сервера: мусор убран, но свободного места всё равно мало — $(free_gb) ГБ. Когда место кончится, агенты перестанут работать. Напиши техспецу: «Покажи, что занимает больше всего места на сервере, ничего не удаляй» — и реши, что убрать."
fi
exit 0
