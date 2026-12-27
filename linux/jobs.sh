#!/usr/bin/env bash
# Looks for a job from Home Assistant. See jobs.mjs.
set -euo pipefail
export PATH="$HOME/.local/bin:$HOME/.bun/bin:$PATH"
set -a; . "$HOME/.config/ai-mechanic/env"; set +a
exec bun "$HOME/ai-mechanic/jobs.mjs"
