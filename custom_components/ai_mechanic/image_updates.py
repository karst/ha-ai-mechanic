"""Which Docker containers have a newer image in their registry.

The Linux side looks it up, without downloading anything. What it sends is
checked again here, and remembered for the overview and the daily report.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .containers import NAME
from .fixes import FixError
from .scanner import is_ignored

if TYPE_CHECKING:
    from .mechanic import Mechanic

WITHIN = 110
NAMED = 8
NO_PROJECT = "without a project"
STATUS = {"newer", "current", "pinned", "local", "unknown"}
REASONS = {
    "private": "the registry wants a login, or does not have it",
    "rate_limit": "the registry allows no more requests for now",
    "network": "the registry didn't answer",
    "too_slow": "it took too long",
}


def _checked(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Keep only what is expected from the Linux side."""
    found = []
    images = result.get("images")
    for item in (images if isinstance(images, list) else [])[:300]:
        if not isinstance(item, dict) or not NAME.fullmatch(str(item.get("name"))):
            continue
        project, newest = str(item.get("project") or ""), str(item.get("newest") or "")
        status = item.get("status")
        found.append(
            {
                "id": str(item.get("id"))[:12],
                "name": item["name"],
                "project": project if NAME.fullmatch(project) else NO_PROJECT,
                "status": status if status in STATUS else "unknown",
                "newest": newest if re.fullmatch(r"[0-9a-f]{16}", newest) else "",
                "fixed": item.get("fixed") is True,
                "reason": REASONS.get(str(item.get("reason")), "it couldn't be compared"),
            }
        )
    return found


async def _look(mechanic: Mechanic) -> list[dict[str, Any]]:
    items = _checked(await mechanic.jobs.async_ask("image_updates", WITHIN))
    mechanic.stored["images"] = {"at": dt_util.now().isoformat(timespec="minutes"), "items": items}
    await mechanic.async_save()
    return items


def _by_project(items: list[dict[str, Any]]) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for item in sorted(items, key=lambda i: (i["project"] == NO_PROJECT, i["project"], i["name"])):
        found.setdefault(item["project"], []).append(item["name"])
    return found


def _wanted(mechanic: Mechanic, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return the ones with a newer image that the user wants to hear about."""
    return [
        i
        for i in items
        if i["status"] == "newer"
        and not is_ignored(
            mechanic.active_ignores(), "container_update", f"{i['name']} {i['project']}"
        )
    ]


async def async_overview(mechanic: Mechanic) -> dict[str, Any]:
    """Look now, and return what Claude can tell about it."""
    items = await _look(mechanic)

    def those(status: str) -> list[dict[str, Any]]:
        return [i for i in items if i["status"] == status]

    wanted = _wanted(mechanic, items)
    return {
        "checked": len(items),
        "newer_image": _by_project(wanted),
        "newer_but_ignored": [i["name"] for i in those("newer") if i not in wanted],
        "up_to_date": len(those("current")),
        "stays_on_its_version": sorted(i["name"] for i in items if i["fixed"])
        + sorted(i["name"] for i in those("pinned")),
        "built_on_the_server": [i["name"] for i in those("local")],
        "could_not_check": {i["name"]: i["reason"] for i in those("unknown")},
        "note": "stays_on_its_version: the compose file names a version, so a later "
        "version isn't seen and doesn't come with an update either.",
    }


def newer_ids(mechanic: Mechanic) -> tuple[str, set[str]]:
    """Return when it was last looked up, and which containers were behind then."""
    last = mechanic.stored["images"] or {}
    # A renewed container has another ID, so it isn't called old anymore.
    return last.get("at", ""), {i["id"] for i in last.get("items", []) if i["status"] == "newer"}


async def async_report_lines(mechanic: Mechanic) -> list[str]:
    """Return the part of the daily report, if there is something new to tell."""
    try:
        items = await _look(mechanic)
    except FixError:
        return []  # no Linux side, or it is busy: tomorrow is fine too
    told = mechanic.stored["told_images"]
    wanted = _wanted(mechanic, items)
    new = [i for i in wanted if told.get(i["name"]) != i["newest"]]
    unknown = {i["name"] for i in items if i["status"] == "unknown"}
    mechanic.stored["told_images"] = {
        # One that can't be reached today isn't new again tomorrow.
        **{name: newest for name, newest in told.items() if name in unknown},
        **{i["name"]: i["newest"] for i in wanted},
    }
    await mechanic.async_save()
    if not new:
        return []
    one = len(wanted) == 1
    lines = [f"🐳 {len(wanted)} container{'' if one else 's'} can be updated:"]
    projects = _by_project(wanted)
    for project, names in projects.items():
        more = f" and {len(names) - NAMED} more" if len(names) > NAMED else ""
        lines.append(f"• {project}: {', '.join(names[:NAMED])}{more}")
    if (first := next(iter(projects))) != NO_PROJECT:
        lines.append(f'Say for example "update {first}".')
    return lines
