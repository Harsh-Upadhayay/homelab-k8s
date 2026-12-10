#!/bin/sh
# Tiny scheduler for the agent sidecar. It lives in the browser's pod (not a
# CronJob) because Chromium only serves its DevTools port on 127.0.0.1, and a
# sidecar shares the pod's loopback. Each step runs at most once per day.
#
#   ANALYZE_HOURS  hours (local TZ) to send new proxies to Gemini, e.g. "1 4"
#   POST_HOUR      hour to publish what the cutter has finished, e.g. "18"
set -u
STATE=/recordings/state
mkdir -p "$STATE"

run_claude() { # $1 = prompt file, $2 = log name
  echo "[agent] $(date '+%F %T') starting $2"
  cd /recordings || return
  claude -p "$(cat "$1")" \
    --mcp-config /agent/mcp.json \
    --allowedTools "mcp__playwright" "Read" "Write" "Edit" "Glob" \
      "Bash(ls:*)" "Bash(mkdir:*)" "Bash(mv:*)" "Bash(rm /recordings/state/attention.txt)" \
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
