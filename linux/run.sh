#!/usr/bin/env bash
# Starts Claude with Telegram. Used by the service, and by hand the first time.
set -euo pipefail
export PATH="$HOME/.local/bin:$HOME/.bun/bin:$PATH"
set -a; . "$HOME/.config/ai-mechanic/env"; set +a
cd "$HOME/ai-mechanic/agent"
bun "$HOME/ai-mechanic/fix-telegram.mjs" || true
exec claude --model "${AI_MECHANIC_MODEL:-sonnet}" --channels plugin:telegram@claude-plugins-official
