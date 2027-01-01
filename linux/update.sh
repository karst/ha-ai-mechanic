#!/usr/bin/env bash
# Updates the Claude side. Keeps your address, key and token.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
[ -f "$HOME/.config/ai-mechanic/env" ] || { echo "Run install.sh first."; exit 1; }
# New files instead of writing into the old ones, because some are running now.
cp -r --remove-destination "$here/agent" "$here/run.sh" "$here/heartbeat.sh" "$here/auto-update.sh" "$here/quiet.sh" "$here/context.sh" "$here/jobs.sh" "$here/jobs.mjs" "$here/compose-edit.mjs" "$here/bluetooth.mjs" "$here/images.mjs" "$here/fresh.mjs" "$here/fix-telegram.mjs" "$here/telegram-rich.mjs" "$HOME/ai-mechanic/"
sed -nE 's/.*"version": *"([^"]+)".*/\1/p' "$here/../custom_components/ai_mechanic/manifest.json" > "$HOME/ai-mechanic/release"
cp "$here"/systemd/* "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now ai-mechanic-update.timer ai-mechanic-jobs.timer
systemctl --user try-restart ai-mechanic.service
echo "✅ Files updated."

# A Claude that was started by hand keeps its old version, and takes the
# Telegram messages away from the service.
start="systemctl --user enable --now ai-mechanic.service ai-mechanic-heartbeat.timer ai-mechanic-refresh.timer ai-mechanic-update.timer ai-mechanic-jobs.timer"
for pid in $(pgrep -u "$(id -u)" -f -- '--channels plugin:telegram' || true); do
  if ! grep -q 'ai-mechanic\.service' "${AI_MECHANIC_PROC:-/proc}/$pid/cgroup" 2>/dev/null; then
    echo "⚠️ Claude is still running in another window, with the old version."
    echo "Type /exit there, and then run this:"
    echo "  $start"
    echo "  systemctl --user restart ai-mechanic.service"
    exit 0
  fi
done
if ! systemctl --user is-active --quiet ai-mechanic.service; then
  echo "⚠️ Claude isn't running in the background yet. Start it with:"
  echo "  $start"
fi
