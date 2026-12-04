#!/usr/bin/env bash
# Checks nightly-cleanup.sh on a fake server tree: old junk goes, everything the agents need stays.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
old() { mkdir -p "$(dirname "$1")"; echo x >"$1"; touch -d "30 days ago" "$1"; }
new() { mkdir -p "$(dirname "$1")"; echo x >"$1"; }

# must go
old "$T/tmp/render-123/frame.png"
old "$T/root/ai-techspec/dashi-plugin-claude-code/plugin/state/telegram/inbox/1.jpg"
old "$T/root/ai-techspec/dashi-plugin-claude-code/plugin/state/telegram/outbox/reel.mp4"
old "$T/root/grok-bridge/state-techspec/inbox/voice.oga"
old "$T/root/.hermes/cache/images/a.png"
old "$T/root/.hermes/profiles/ai-video/cache/videos/b.mp4"
old "$T/root/montage-work/tmp/copy-191.mp4"
# must stay
new "$T/tmp/render-now/frame.png"                                                   # fresh temp file
old "$T/tmp/tmux-0/default"                                                          # tmux socket dir
old "$T/root/ai-techspec/dashi-plugin-claude-code/plugin/state/telegram/inbox/price.pdf"  # owner's document
old "$T/root/ai-techspec/core/MEMORY.md"                                             # agent memory
old "$T/root/ai-techspec/CLAUDE.md"
old "$T/root/grok-team/montage/output/final.mp4"                                     # finished reel
old "$T/root/.hermes/profiles/ai-video/memories/facts.md"
old "$T/root/.hermes/cache/documents/brief.docx"
new "$T/root/grok-bridge/state-techspec/inbox/today.jpg"                            # fresh media
old "$T/root/reels-montage/venv/lib/x.py"                                            # installed program
mkdir -p "$T/var/log"

out=$(CLEAN_ROOT="$T" MIN_FREE_GB=0 bash "$HERE/nightly-cleanup.sh" 2>&1) || { echo "FAIL: non-zero exit"; echo "$out"; exit 1; }
fail=0
for f in tmp/render-123/frame.png \
  root/ai-techspec/dashi-plugin-claude-code/plugin/state/telegram/inbox/1.jpg \
  root/ai-techspec/dashi-plugin-claude-code/plugin/state/telegram/outbox/reel.mp4 \
  root/grok-bridge/state-techspec/inbox/voice.oga root/.hermes/cache/images/a.png \
  root/.hermes/profiles/ai-video/cache/videos/b.mp4 root/montage-work/tmp/copy-191.mp4; do
  [ -e "$T/$f" ] && { echo "FAIL: not removed $f"; fail=1; }
done
for f in tmp/render-now/frame.png tmp/tmux-0/default \
  root/ai-techspec/dashi-plugin-claude-code/plugin/state/telegram/inbox/price.pdf \
  root/ai-techspec/core/MEMORY.md root/ai-techspec/CLAUDE.md root/grok-team/montage/output/final.mp4 \
  root/.hermes/profiles/ai-video/memories/facts.md root/.hermes/cache/documents/brief.docx \
  root/grok-bridge/state-techspec/inbox/today.jpg root/reels-montage/venv/lib/x.py; do
  [ -e "$T/$f" ] || { echo "FAIL: removed $f"; fail=1; }
done
grep -q "итог: освобождено" "$T/var/log/nightly-cleanup.log" || { echo "FAIL: no summary in log"; fail=1; }

# --dry-run deletes nothing
old "$T/tmp/again/old.png"
CLEAN_ROOT="$T" MIN_FREE_GB=0 bash "$HERE/nightly-cleanup.sh" --dry-run >/dev/null 2>&1
[ -e "$T/tmp/again/old.png" ] || { echo "FAIL: dry-run deleted a file"; fail=1; }

# low space → finds the techspec's bot (Grok env), never sends in dry-run
mkdir -p "$T/root/grok-bridge"; printf 'TELEGRAM_BOT_TOKEN=123:abc\nALLOWED_CHAT=555,777\n' >"$T/root/grok-bridge/techspec.env"
out=$(CLEAN_ROOT="$T" MIN_FREE_GB=999999 bash "$HERE/nightly-cleanup.sh" --dry-run 2>&1)
echo "$out" | grep -q "написал бы владельцу (чат 555)" || { echo "FAIL: low-space notice not addressed to owner"; echo "$out"; fail=1; }

# installer writes the unit files and a 04:00 timer
U="$T/units"; mkdir -p "$U"
BIN="$T/bin-cleanup.sh" UNIT_DIR="$U" NO_SYSTEMCTL=1 CLEAN_ROOT="$T" MIN_FREE_GB=0 bash "$HERE/setup-nightly-cleanup.sh" >/dev/null 2>&1 \
  || { echo "FAIL: installer failed"; fail=1; }
grep -q "OnCalendar=\*-\*-\* 04:00:00" "$U/nightly-cleanup.timer" || { echo "FAIL: timer not 04:00"; fail=1; }
grep -q "ExecStart=/bin/bash $T/bin-cleanup.sh" "$U/nightly-cleanup.service" || { echo "FAIL: service ExecStart"; fail=1; }

# «curl | bash»: installer alone fetches the cleaner from RAW
U2="$T/units2"; mkdir -p "$U2"
cat "$HERE/setup-nightly-cleanup.sh" | RAW="file://$HERE" BIN="$T/bin2.sh" UNIT_DIR="$U2" NO_SYSTEMCTL=1 CLEAN_ROOT="$T" MIN_FREE_GB=0 bash >/dev/null 2>&1 \
  || { echo "FAIL: curl|bash install failed"; fail=1; }
cmp -s "$T/bin2.sh" "$HERE/nightly-cleanup.sh" || { echo "FAIL: fetched cleaner differs"; fail=1; }

[ "$fail" = 0 ] && echo "OK: ночная чистка убирает только старый мусор"
exit "$fail"
