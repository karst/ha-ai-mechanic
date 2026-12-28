#!/usr/bin/env bash
# Installs the newest version whose tests passed on GitHub (the stable branch).
set -euo pipefail

main() {
  local base="$HOME/ai-mechanic" new release asked=no
  # shellcheck disable=SC1091
  . "$HOME/.config/ai-mechanic/env"
  if [ -e "$base/update-now" ]; then
    asked=yes
    rm -f "$base/update-now"
    # Tell Home Assistant right after this, so the user hears that it's done.
    trap 'sleep 5; systemctl --user start --no-block ai-mechanic-heartbeat.service' EXIT
  fi
  [ "$asked" = yes ] || [ "${AI_MECHANIC_AUTO_UPDATE:-yes}" != "no" ] || return 0

  if [ ! -d "$base/source/.git" ]; then
    git init -q "$base/source"
    git -C "$base/source" remote add origin "${AI_MECHANIC_REPO:-https://github.com/karst/ha-ai-mechanic}"
  fi
  git -C "$base/source" fetch -q --depth 1 origin stable
  new="$(git -C "$base/source" rev-parse FETCH_HEAD)"
  release="$(git -C "$base/source" show "$new:custom_components/ai_mechanic/manifest.json" |
    sed -nE 's/.*"version": *"([^"]+)".*/\1/p')"
  if [ "$new" = "$(cat "$base/version" 2>/dev/null || true)" ] &&
    [ "$release" = "$(cat "$base/release" 2>/dev/null || true)" ]; then
    return 0
  fi

  # Don't cut off a conversation: wait until it has been quiet for 10 minutes.
  if [ "$asked" = no ] && ! bash "$base/quiet.sh"; then
    echo "In use, trying again later."
    return 0
  fi
  git -C "$base/source" checkout -q -f --detach "$new"
  bash "$base/source/linux/update.sh"
  echo "$new" > "$base/version"
}

main
exit
