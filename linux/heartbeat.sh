#!/usr/bin/env bash
# Tells Home Assistant that Claude is running, and compares versions.
# Silence makes Home Assistant warn you.
set -euo pipefail
base="$HOME/ai-mechanic"
# shellcheck disable=SC1091
. "$HOME/.config/ai-mechanic/env"
tmux -L ai-mechanic has-session -t mechanic 2>/dev/null || exit 0

ours="$(cat "$base/release" 2>/dev/null || true)"
auto=true
[ "${AI_MECHANIC_AUTO_UPDATE:-yes}" != "no" ] || auto=false

# The key goes in through stdin, so it doesn't show up in the process list.
answer="$(printf 'header = "Authorization: Bearer %s"\n' "$AI_MECHANIC_KEY" |
  curl -fsS -m 20 -X POST -K - -H 'Content-Type: application/json' \
    -d "{\"version\": \"$ours\", \"auto_update\": $auto}" \
    "$AI_MECHANIC_URL/api/ai_mechanic/heartbeat")"
theirs="$(sed -nE 's/.*"version": *"([0-9]+\.[0-9]+\.[0-9]+)".*/\1/p' <<< "$answer")"
[ -n "$theirs" ] || exit 0

# The user asked for it in Telegram, so don't wait for a quiet moment.
if grep -qE '"update_now": *true' <<< "$answer"; then
  touch "$base/update-now"
  systemctl --user start --no-block ai-mechanic-update.service
  exit 0
fi

# Home Assistant is ahead: fetch the newest tested version now.
if [ "$theirs" != "$ours" ] && [ "$(printf '%s\n%s\n' "$ours" "$theirs" | sort -V | tail -1)" = "$theirs" ]; then
  systemctl --user start --no-block ai-mechanic-update.service
  [ "$auto" = false ] || exit 0 # it restarts Claude too, so don't do that here
fi

# After a long chat and an hour of quiet, start a fresh one. Claude gets its
# notes back, and a short conversation uses less.
chat="$(find "$HOME/.claude/projects" -path '*ai-mechanic-agent*' -name '*.jsonl' -printf '%T@ %p\n' 2>/dev/null |
  sort -n | tail -1 | cut -d' ' -f2-)"
if [ -n "$chat" ] && [ "$chat" != "$(cat "$base/refreshed" 2>/dev/null || true)" ] &&
  [ -n "$(find "$chat" -mmin +60 -size +150k)" ]; then
  echo "$chat" > "$base/refreshed"
  systemctl --user try-restart ai-mechanic.service
fi

# This chat misses new tools. Don't wait long, but try only once for a version.
if grep -qE '"new_tools": *true' <<< "$answer" &&
  [ "$theirs" != "$(cat "$base/tools-version" 2>/dev/null || true)" ]; then
  bash "$base/quiet.sh" || exit 0 # in use, so next time
  echo "$theirs" > "$base/tools-version"
  echo "$theirs" > "$base/ha-version"
  systemctl --user try-restart ai-mechanic.service
  exit 0
fi

# Home Assistant changed version: Claude only sees new tools after a restart.
seen="$(cat "$base/ha-version" 2>/dev/null || true)"
if [ "$theirs" != "$seen" ]; then
  if [ -n "$seen" ]; then
    bash "$base/quiet.sh" || exit 0 # in use, so next time
    systemctl --user try-restart ai-mechanic.service
  fi
  echo "$theirs" > "$base/ha-version"
fi
