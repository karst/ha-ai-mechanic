#!/usr/bin/env bash
# Installs the Claude side of AI Mechanic for the current user.
set -euo pipefail
export PATH="$HOME/.local/bin:$HOME/.bun/bin:$PATH"
here="$(cd "$(dirname "$0")" && pwd)"

[ "$(id -u)" -ne 0 ] || { echo "Run this as your normal user, not as root."; exit 1; }
missing=()
for tool in claude bun tmux curl git systemctl; do
  command -v "$tool" >/dev/null || missing+=("$tool")
done
if [ ${#missing[@]} -gt 0 ]; then
  echo "Install these first: ${missing[*]}"
  echo "See 'Before you start' in the README."
  exit 1
fi

read -rp "Home Assistant address [http://homeassistant.local:8123]: " url
url="${url:-http://homeassistant.local:8123}"; url="${url%/}"
read -rsp "Key from AI Mechanic (stays hidden): " key; echo
read -rsp "Telegram bot token (stays hidden): " token; echo
[[ "$url" =~ ^https?://[A-Za-z0-9.:_/-]+$ ]] || { echo "That address doesn't look right."; exit 1; }
[[ "$key" =~ ^[A-Za-z0-9_-]{20,}$ ]] || { echo "That key doesn't look right."; exit 1; }
[[ "$token" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo "That bot token doesn't look right."; exit 1; }

echo "Testing the connection..."
if ! printf 'header = "Authorization: Bearer %s"\n' "$key" |
  curl -fsS -m 20 -K - -H 'Content-Type: application/json' \
    -d '{"jsonrpc":"2.0","id":1,"method":"ping"}' "$url/api/ai_mechanic/mcp" >/dev/null; then
  echo "Home Assistant didn't accept this. Check the address and the key."
  exit 1
fi

umask 077
mkdir -p "$HOME/.config/ai-mechanic" "$HOME/.config/systemd/user" \
  "$HOME/.claude/channels/telegram" "$HOME/ai-mechanic"
printf 'AI_MECHANIC_URL=%s\nAI_MECHANIC_KEY=%s\nAI_MECHANIC_MODEL=sonnet\n' "$url" "$key" \
  > "$HOME/.config/ai-mechanic/env"
printf 'TELEGRAM_BOT_TOKEN=%s\n' "$token" > "$HOME/.claude/channels/telegram/.env"
# New files instead of writing into the old ones, because some are running now.
cp -r --remove-destination "$here/agent" "$here/run.sh" "$here/heartbeat.sh" "$here/auto-update.sh" "$here/quiet.sh" "$here/context.sh" "$here/jobs.sh" "$here/jobs.mjs" "$here/compose-edit.mjs" "$here/bluetooth.mjs" "$here/images.mjs" "$here/fresh.mjs" "$here/fix-telegram.mjs" "$here/telegram-rich.mjs" "$HOME/ai-mechanic/"
chmod 700 "$HOME/ai-mechanic/"*.sh
sed -nE 's/.*"version": *"([^"]+)".*/\1/p' "$here/../custom_components/ai_mechanic/manifest.json" > "$HOME/ai-mechanic/release"
cp "$here"/systemd/* "$HOME/.config/systemd/user/"
systemctl --user daemon-reload

echo "✅ Installed. Continue with 'Connect Telegram' in the README."
