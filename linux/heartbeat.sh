#!/usr/bin/env bash
# Tells Home Assistant that Claude is running. Silence makes it warn you.
set -euo pipefail
. "$HOME/.config/ai-mechanic/env"
tmux -L ai-mechanic has-session -t mechanic 2>/dev/null || exit 0
# The key goes in through stdin, so it doesn't show up in the process list.
printf 'header = "Authorization: Bearer %s"\n' "$AI_MECHANIC_KEY" |
  curl -fsS -m 20 -o /dev/null -X POST -K - "$AI_MECHANIC_URL/api/ai_mechanic/heartbeat"
