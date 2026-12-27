#!/usr/bin/env bash
# Gives Claude back what it knew, when it starts or its context was shortened.
set -uo pipefail
# shellcheck disable=SC1091
. "$HOME/.config/ai-mechanic/env"
printf 'header = "Authorization: Bearer %s"\n' "$AI_MECHANIC_KEY" |
  curl -fsS -m 10 -X POST -K - -H 'Content-Type: application/json' \
    -d '{"recall": true}' "$AI_MECHANIC_URL/api/ai_mechanic/heartbeat" 2>/dev/null ||
  echo "Your notes couldn't be loaded. Use the tool recall when the user writes."
exit 0
