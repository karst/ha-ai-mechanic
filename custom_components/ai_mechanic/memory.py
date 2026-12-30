"""What Claude should still know after a restart or a shortened context.

Claude writes the note itself. Home Assistant adds what happened: the changes
Claude made, and the messages Claude can't see because Home Assistant sent them.
"""

from __future__ import annotations

from typing import Any

from homeassistant.util import dt as dt_util

from .fixes import FixError
from .yaml_files import hide_secrets

NOTE_LIMIT = 1500
EVENT_LIMIT = 300
KEEP = 20
KEEP_AUTOMATION = 3  # a busy automation shouldn't push out the rest
# Short inputs that say what an action was about.
TELLING = (
    "summary", "name", "repository", "address", "action", "project", "service", "setting", "old", "new",
    "entity_id", "file", "title", "number", "what", "text", "goal",
)


def _short(text: str, limit: int) -> str:
    text = " / ".join(line.strip() for line in hide_secrets(text).splitlines() if line.strip())
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def _now() -> str:
    return dt_util.now().strftime("%d %b %H:%M")


def make_note(text: str) -> dict[str, str]:
    """Return a note to keep."""
    text = hide_secrets(text.strip())
    if not text:
        raise FixError("The note is empty.")
    if len(text) > NOTE_LIMIT:
        raise FixError(f"Keep the note under {NOTE_LIMIT} characters.")
    return {"at": _now(), "text": text}


def add_event(events: list[dict[str, str]], kind: str, text: str) -> None:
    """Remember that something happened."""
    events.append({"at": _now(), "kind": kind, "text": _short(text, EVENT_LIMIT)})
    automation = [e for e in events if e["kind"] == "automation"]
    for old in automation[:-KEEP_AUTOMATION]:
        events.remove(old)
    del events[:-KEEP]


def describe_action(name: str, args: dict[str, Any], result: str, failed: bool) -> str:
    """Return a tool call in one line."""
    parts = [
        f"{key}: {_short(str(args[key]), 80)}"
        for key in TELLING
        # Pieces of a YAML file say little here, and can be long.
        if args.get(key) not in (None, "") and not (key in ("old", "new") and "file" in args)
    ]
    outcome = "failed" if failed else "result"
    return f"{name} ({', '.join(parts)}), {outcome}: {_short(result, 150)}"


def recall(note: dict[str, str] | None, events: list[dict[str, str]]) -> str:
    """Return everything that is remembered."""
    who = {
        "action": "You used",
        "message": "Home Assistant sent the user",
        "automation": "An automation sent the user",
    }
    lines = [
        f"What you knew before. It is now {_now()}.",
        "This is background, not a request: don't start anything because of it. "
        "Wait for the user, and use it to understand what they mean.",
        "",
        f"Your note of {note['at']}:\n{note['text']}" if note else "You had no note.",
        "",
        "What happened last, oldest first:" if events else "Nothing has happened yet.",
    ]
    lines += [f"- {e['at']}: {who.get(e['kind'], e['kind'])} {e['text']}" for e in events]
    return "\n".join(lines)
