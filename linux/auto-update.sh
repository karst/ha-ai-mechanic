#!/usr/bin/env bash
# Installs the newest version whose tests passed on GitHub (the stable branch).
set -euo pipefail

main() {
  local base="$HOME/ai-mechanic" new
  # shellcheck disable=SC1091
  . "$HOME/.config/ai-mechanic/env"
  [ "${AI_MECHANIC_AUTO_UPDATE:-yes}" != "no" ] || return 0

  if [ ! -d "$base/source/.git" ]; then
    git init -q "$base/source"
    git -C "$base/source" remote add origin "${AI_MECHANIC_REPO:-https://github.com/karst/ha-ai-mechanic}"
  fi
  git -C "$base/source" fetch -q --depth 1 origin stable
  new="$(git -C "$base/source" rev-parse FETCH_HEAD)"
  [ "$new" != "$(cat "$base/version" 2>/dev/null || true)" ] || return 0

  # Don't cut off a conversation: wait until it has been quiet for 10 minutes.
  if [ -n "$(find "$HOME/.claude/projects" -path '*ai-mechanic-agent*' -name '*.jsonl' -mmin -10 -print -quit 2>/dev/null)" ]; then
    echo "In use, trying again later."
    return 0
  fi
  git -C "$base/source" checkout -q -f --detach "$new"
  bash "$base/source/linux/update.sh"
  echo "$new" > "$base/version"
}

main
exit
