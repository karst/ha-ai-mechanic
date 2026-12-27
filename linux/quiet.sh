#!/usr/bin/env bash
# Succeeds if nobody has chatted with Claude for 10 minutes.
[ -z "$(find "$HOME/.claude/projects" -path '*ai-mechanic-agent*' -name '*.jsonl' -mmin -10 -print -quit 2>/dev/null)" ]
