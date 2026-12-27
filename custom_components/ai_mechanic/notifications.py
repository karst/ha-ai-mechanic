"""Read, search and dismiss the notifications in Home Assistant."""

from __future__ import annotations

from typing import Any

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant

from .fixes import FixError
from .yaml_files import hide_secrets

# Warnings about access. They can be read, but not cleared from a chat.
SECURITY = {"http-login", "ip-ban"}
OWN_TITLE = "AI Mechanic"
AROUND = 1  # lines shown before and after a match
MAX_TEXT = 8000
MAX_LIST = 80


def current(hass: HomeAssistant) -> list[dict[str, str]]:
    """Return all notifications, newest first."""
    stored = hass.data.get(persistent_notification.DOMAIN) or {}
    found = [
        {
            "id": str(n["notification_id"]),
            "title": str(n.get("title") or "").strip() or "(no title)",
            "created": n["created_at"].isoformat(timespec="minutes"),
            "text": hide_secrets(str(n["message"])),
        }
        for n in stored.values()
    ]
    return sorted(found, key=lambda n: n["created"], reverse=True)


def _pick(hass: HomeAssistant, title: str | None) -> list[dict[str, str]]:
    wanted = (title or "").strip().lower()
    return [n for n in current(hass) if wanted in n["title"].lower() or wanted == n["id"].lower()]


def _matching(text: str, search: str) -> str:
    lines = text.splitlines()
    keep = {
        near
        for at, line in enumerate(lines)
        if search in line.lower()
        for near in range(at - AROUND, at + AROUND + 1)
        if 0 <= near < len(lines)
    }
    return "\n".join(lines[at] for at in sorted(keep))


def read(hass: HomeAssistant, title: str | None, search: str | None) -> dict[str, Any]:
    """Return notifications, or only the lines that contain a text."""
    chosen = _pick(hass, title)
    search = (search or "").strip().lower()
    if search:
        chosen = [
            {**n, "text": n["text"] if search in n["title"].lower() else found}
            for n in chosen
            if (found := _matching(n["text"], search)) or search in n["title"].lower()
        ]
    result: dict[str, Any] = {"count": len(chosen)}
    shown: list[dict[str, str]] = []
    room = MAX_TEXT
    for notification in chosen[:MAX_LIST]:
        text = notification["text"]
        if len(text) > room:
            if not shown:  # one long notification: show its beginning
                shown.append({**notification, "text": f"{text[:room]}…"})
                result["note"] = "This one is cut off. Use search to find a part of it."
            else:
                result["note"] = "Not all are shown. Use title or search."
            break
        room -= len(text) + 100
        shown.append(notification)
    if "note" in result and len(chosen) > 1:
        # Too much for everything: the titles say what there is to choose from.
        titles = [n["title"] for n in chosen[:MAX_LIST]]
        return {**result, "titles": titles, "first": shown[0]}
    return {**result, "notifications": shown}


def dismiss(hass: HomeAssistant, title: str, count: int) -> str:
    """Dismiss every notification with this in its title."""
    if len(title.strip()) < 3:
        raise FixError("Use at least three letters of the title.")
    chosen = [n for n in _pick(hass, title) if n["id"] not in SECURITY]
    if not chosen:
        raise FixError(
            "There is nothing with that title that I may dismiss. Warnings about "
            "logging in have to be cleared in Home Assistant itself."
        )
    if len(chosen) != count:
        raise FixError(
            f"This would dismiss {len(chosen)} notifications, not {count}. "
            "Tell the user, and try again with the right number."
        )
    for notification in chosen:
        persistent_notification.async_dismiss(hass, notification["id"])
    return f"Dismissed {len(chosen)}."
