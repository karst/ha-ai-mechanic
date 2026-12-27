#!/usr/bin/env bash
# Updates the Claude side. Keeps your address, key and token.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
[ -f "$HOME/.config/ai-mechanic/env" ] || { echo "Run install.sh first."; exit 1; }
cp -r "$here/agent" "$here/run.sh" "$here/heartbeat.sh" "$here/auto-update.sh" "$HOME/ai-mechanic/"
cp "$here"/systemd/* "$HOME/.config/systemd/user/"
systemctl --user daemon-reload
systemctl --user enable --now ai-mechanic-update.timer
systemctl --user try-restart ai-mechanic.service
echo "✅ Updated."
