#!/bin/sh
# Tiny scheduler for the agent. Each step runs at most once per day.
#
#   ANALYZE_HOURS  hours (local TZ) to send new proxies to Gemini, e.g. "1 4"
#   POST_HOUR      hour to publish what the cutter has finished, e.g. "18"
#   BROWSER        name of the instance in the browsers app to drive
#   GAME           game name the prompts use
set -u
STATE=/recordings/state
BASE="http://b-${BROWSER}.browsers.svc.cluster.local"
mkdir -p "$STATE"

# MCP config pointing at the shared browser, written fresh so BROWSER can change.
cat > /tmp/mcp.json <<JSON
{"mcpServers": {"browser": {"type": "http", "url": "${BASE}:8931/mcp"}}}
JSON

run_claude() { # $1 = prompt file, $2 = log name
  echo "[agent] $(date '+%F %T') starting $2"
  cd /recordings || return
  # The prompts are templates: fill in the game and this browser's file drop.
  prompt=$(sed -e "s|{{GAME}}|${GAME}|g" -e "s|{{FILES}}|${BASE}:8000/files|g" "$1")
  claude -p "$prompt" \
    --mcp-config /tmp/mcp.json \
    --allowedTools "mcp__browser" "Read" "Write" "Edit" "Glob" \
      "Bash(ls:*)" "Bash(mkdir:*)" "Bash(rm:*)" "Bash(curl:*)" \
    --max-turns 300 \
    >"$STATE/agent-$2.log" 2>&1
  echo "[agent] $(date '+%F %T') finished $2 (exit $?)"
}

while true; do
  hour=$(date +%-H); day=$(date +%F)
  for h in $ANALYZE_HOURS; do
    if [ "$hour" -eq "$h" ] && [ ! -e "$STATE/ran-analyze-$day-$h" ]; then
      touch "$STATE/ran-analyze-$day-$h"
      run_claude /agent/analyze.md analyze
    fi
  done
  if [ "$hour" -eq "$POST_HOUR" ] && [ ! -e "$STATE/ran-post-$day" ]; then
    touch "$STATE/ran-post-$day"
    run_claude /agent/post.md post
  fi
  find "$STATE" -name 'ran-*' -mtime +3 -delete 2>/dev/null
  sleep 300
done
