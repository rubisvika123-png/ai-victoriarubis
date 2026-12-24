#!/usr/bin/env bash
# Agents on Google (Antigravity) read MCP from ~/.gemini/config/mcp_config.json (22.12.2026):
# setup-browser.sh must add the browser there (preserving existing servers, tolerating empty file),
# work even without Claude/Cursor folders, and do nothing without ~/.gemini/config or /etc/google-team.json.
set -uo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
mkdir -p "$T/agents/ai-techspec/dashi-plugin-claude-code/plugin" "$T/home/.gemini/config" "$T/home_empty/.gemini/config" "$T/home_claude"
echo '{"mcpServers":{"dashi":{"command":"bun"}}}' >"$T/agents/ai-techspec/dashi-plugin-claude-code/plugin/.mcp.json"
echo '{"mcpServers":{"github":{"serverUrl":"https://api.githubcopilot.com/mcp/"}}}' >"$T/home/.gemini/config/mcp_config.json"
: >"$T/home_empty/.gemini/config/mcp_config.json"

run() {
  HOME="$1" AGENT_BROWSER_CONNECT_ONLY=1 AGENT_BROWSER_AGENTS_ROOT="$2" AGENT_BROWSER_PORT=9999 \
    AGENT_BROWSER_GOOGLE_CONFIG="$T/no-team.json" AGENT_BROWSER_GOOGLE_UNITS=none \
    AGENT_BROWSER_GROK_UNITS=none bash "$HERE/setup-browser.sh" >/dev/null 2>&1
}

# 1. Google server with existing github MCP: keeps github, adds playwright, 0600 permissions.
run "$T/home" "$T/empty-agents" || { echo "FAIL: Google-only run exited non-zero"; exit 1; }
python3 - "$T/home/.gemini/config/mcp_config.json" <<'PY' || { echo "FAIL: google mcp"; exit 1; }
import json, os, stat, sys
c = json.load(open(sys.argv[1]))["mcpServers"]
assert "github" in c, "kept existing github server"
assert "http://127.0.0.1:9999" in c["playwright"]["args"], "browser wired for Google"
assert c["playwright"]["disabled"] is False
assert stat.S_IMODE(os.stat(sys.argv[1]).st_mode) == 0o600
PY

# 2. Tolerates 0-byte mcp_config.json created by agy on first run.
run "$T/home_empty" "$T/empty-agents" || { echo "FAIL: empty mcp_config.json failed"; exit 1; }
python3 - "$T/home_empty/.gemini/config/mcp_config.json" <<'PY' || { echo "FAIL: empty google mcp"; exit 1; }
import json, sys
c = json.load(open(sys.argv[1]))["mcpServers"]
assert "http://127.0.0.1:9999" in c["playwright"]["args"]
PY

# 3. Claude-only server: does not create ~/.gemini.
run "$T/home_claude" "$T/agents" || { echo "FAIL: Claude-only run exited non-zero"; exit 1; }
[ ! -e "$T/home_claude/.gemini" ] || { echo "FAIL: created ~/.gemini on a Claude-only server"; exit 1; }

echo "PASS: browser wired for Google agents"
