"""Requests for abilities that Claude doesn't have yet.

The user pastes them to whoever maintains AI Mechanic.
"""

from __future__ import annotations

from typing import Any

from homeassistant.const import __version__ as HA_VERSION
from homeassistant.util import dt as dt_util

from .const import VERSION
from .fixes import FixError
from .yaml_files import hide_secrets

KEEP = 10
# Together with the headings this fits in one Telegram message.
LIMITS = {"goal": 300, "stopped_by": 600, "needs": 900, "details": 900}


def make_request(
    args: dict[str, Any], claude_version: str | None, tools: list[str]
) -> dict[str, str]:
    """Return a request with everything needed to act on it."""
    parts = {}
    for key, limit in LIMITS.items():
        text = hide_secrets(str(args.get(key) or "").strip())
        parts[key] = text if len(text) <= limit else f"{text[: limit - 1]}…"
    if not parts["goal"] or not parts["needs"]:
        raise FixError("Say what the user wants and what you need for it.")
    lines = [
        "🧩 AI Mechanic needs a new ability",
        "",
        f"Goal: {parts['goal']}",
        f"What stopped me: {parts['stopped_by'] or 'I have no tool for this.'}",
        f"What I need: {parts['needs']}",
    ]
    if parts["details"]:
        lines.append(f"Details: {parts['details']}")
    lines += [
        "",
        f"Versions: Home Assistant {HA_VERSION}, AI Mechanic {VERSION}, "
        f"Linux side {claude_version or 'unknown'}",
        f"Tools I have: {', '.join(tools)}",
    ]
    return {
        "date": dt_util.now().date().isoformat(),
        "goal": parts["goal"],
        "text": "\n".join(lines),
    }


def add_request(saved: list[dict[str, str]], request: dict[str, str]) -> None:
    """Keep a request. A newer one for the same goal replaces the old one."""
    saved[:] = [r for r in saved if r["goal"].lower() != request["goal"].lower()]
    saved.append(request)
    del saved[:-KEEP]
