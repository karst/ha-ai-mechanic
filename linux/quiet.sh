#!/usr/bin/env bash
# Succeeds if Claude can restart without cutting off a conversation: nobody has
# chatted for 10 minutes, or for 2 while the last answer is finished. An open
# question for approval isn't a finished answer.
export PATH="$HOME/.bun/bin:$PATH"
used() {
  [ -n "$(find "$HOME/.claude/projects" -path '*ai-mechanic-agent*' -name '*.jsonl' -mmin "-$1" -print -quit 2>/dev/null)" ]
}
used 10 || exit 0
! used 2 && bun "$HOME/ai-mechanic/fresh.mjs"
