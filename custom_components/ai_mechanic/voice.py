"""Which devices Alexa and Google can see and control, through Home Assistant Cloud.

Works with the same settings as Settings > Voice assistants > Expose. Locks,
alarms, doors and gates can't be shared from here. Reads no account details.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from homeassistant.components.homeassistant.exposed_entities import (
    async_expose_entity,
    async_get_assistant_settings,
    async_get_entity_settings,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .const import PROTECTED_DOMAINS
from .fixes import PROTECTED, FixError
from .switching import OPENS, _names

_LOGGER = logging.getLogger(__name__)
ASSISTANTS = {"alexa": "cloud.alexa", "google": "cloud.google_assistant"}
SAY = {
    "alexa": "Alexa, discover devices",
    "google": "Hey Google, sync my devices",
}
KINDS = {
    "binary_sensor", "climate", "cover", "fan", "humidifier", "input_boolean", "light",
    "media_player", "scene", "sensor", "switch", "vacuum", "water_heater",
}
# Names of covers that open the home. A blind or curtain is fine.
WAY_IN = {"door", "garage", "gate"}
GARAGE = re.compile(r"garage", re.I)
MAX_AT_ONCE = 20
MAX_LISTED = 150
SYNC = 20


def _cloud(hass: HomeAssistant) -> Any | None:
    cloud = hass.data.get("cloud")
    return cloud if cloud is not None and getattr(cloud, "is_logged_in", False) else None


def _status(hass: HomeAssistant) -> dict[str, str]:
    """Return whether each assistant is on in Home Assistant Cloud."""
    if (cloud := _cloud(hass)) is None:
        return dict.fromkeys(ASSISTANTS, "Home Assistant Cloud isn't signed in")
    if getattr(cloud, "subscription_expired", False):
        return dict.fromkeys(ASSISTANTS, "the Home Assistant Cloud subscription has ended")
    prefs = cloud.client.prefs
    return {
        "alexa": "on" if prefs.alexa_enabled else "off in Home Assistant Cloud",
        "google": "on" if prefs.google_enabled else "off in Home Assistant Cloud",
    }


def _spoken(hass: HomeAssistant, entity_id: str) -> list[str]:
    """Return the names it listens to. Alexa only uses the first."""
    state = hass.states.get(entity_id)
    entry = er.async_get(hass).async_get(entity_id)
    if entry and (names := er.async_get_entity_aliases(hass, entry)):
        return names
    return [state.name if state else entity_id]


def _off_limits(hass: HomeAssistant, state: State) -> bool:
    registry = er.async_get(hass)
    entry = registry.async_get(state.entity_id)
    if state.domain in PROTECTED_DOMAINS or (
        entry
        and entry.device_id
        and any(
            e.domain in PROTECTED_DOMAINS
            for e in er.async_entries_for_device(registry, entry.device_id)
        )
    ):
        return True
    return bool(PROTECTED.search(_names(hass, state)))


def _opens(hass: HomeAssistant, state: State) -> bool:
    """Return whether it could let someone in. A sensor only tells."""
    if state.domain in ("light", "sensor", "binary_sensor", "climate", "media_player"):
        return False
    names = _names(hass, state)
    return bool(
        state.attributes.get("device_class") in WAY_IN
        or OPENS.search(names)
        or (state.domain != "fan" and GARAGE.search(names))
    )


def _shared(hass: HomeAssistant) -> dict[str, set[str]]:
    return {
        name: {
            entity_id
            for entity_id, settings in async_get_assistant_settings(hass, key).items()
            if settings.get("should_expose") and hass.states.get(entity_id)
        }
        for name, key in ASSISTANTS.items()
    }


def list_shared(hass: HomeAssistant, search: str | None) -> dict[str, Any]:
    """Return what the assistants can see now."""
    shared = _shared(hass)
    found, hidden = [], 0
    for entity_id in sorted(set().union(*shared.values())):
        state = hass.states.get(entity_id)
        if _off_limits(hass, state):
            hidden += 1
            continue
        names = _spoken(hass, entity_id)
        if search and search.lower() not in f"{entity_id} {state.name} {' '.join(names)}".lower():
            continue
        found.append(
            {
                "entity_id": entity_id,
                "names": names,
                "assistants": [a for a, ids in shared.items() if entity_id in ids],
            }
        )
    return {
        "status": _status(hass),
        "total": len(found),
        "shared": found[:MAX_LISTED],
        "locks_or_alarms_not_shown": hidden,
    }


async def async_share(
    hass: HomeAssistant,
    entity_ids: list[str],
    assistants: list[str],
    share: bool,
    names: list[str],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Share entities or stop that. Returns the result, and how to undo it."""
    entity_ids = list(dict.fromkeys(entity_ids))
    if not 1 <= len(entity_ids) <= MAX_AT_ONCE:
        raise FixError(f"Choose 1 to {MAX_AT_ONCE} entities.")
    if not assistants or set(assistants) - set(ASSISTANTS):
        raise FixError("Choose alexa, google or both.")
    status = _status(hass)
    if not_on := [f"{a}: {status[a]}" for a in assistants if status[a] != "on"]:
        raise FixError(
            f"That can't be set from here ({', '.join(not_on)}). See Settings > Voice assistants."
        )
    names = [" ".join(n.split()) for n in names if n.strip()]
    registry = er.async_get(hass)
    if names:
        if not share or len(entity_ids) > 1:
            raise FixError("Names can only be set while sharing one entity.")
        if len(names) > 5 or any(len(n) > 50 or not re.fullmatch(r"[\w .'&-]+", n) for n in names):
            raise FixError("Use at most 5 short names, with only letters and numbers.")
        if registry.async_get(entity_ids[0]) is None:
            raise FixError("This entity has no unique ID, so it can't get another name.")
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        if state is None:
            raise FixError(f"{entity_id} doesn't exist. Use find_entities.")
        if _off_limits(hass, state) or PROTECTED.search(" ".join(names)):
            raise FixError("Locks and alarms are off limits.")
        if share and state.domain not in KINDS:
            raise FixError(f"{entity_id} is of a kind that I don't share, such as a script or camera.")
        if share and _opens(hass, state):
            raise FixError(
                f"{state.name} could let someone in, so I don't share it. Anyone who can talk "
                "to the speaker could use it."
            )

    undo: dict[str, Any] = {"kind": "voice", "before": []}
    for entity_id in entity_ids:
        entry = registry.async_get(entity_id)
        undo["before"].append(
            {
                "entity_id": entity_id,
                "shared": {a: _is_shared(hass, a, entity_id) for a in assistants},
                "names": [None if n is er.COMPUTED_NAME else n for n in entry.aliases]
                if names and entry
                else None,
            }
        )
        if names and entry:
            old = list(entry.aliases) or [er.COMPUTED_NAME]
            spoken = {n.lower() for n in names}
            rest = [n for n in old if n is er.COMPUTED_NAME or n.lower() not in spoken]
            registry.async_update_entity(entity_id, aliases=[*names, *rest])
        for assistant in assistants:
            async_expose_entity(hass, ASSISTANTS[assistant], entity_id, share)

    result: dict[str, Any] = {
        "now": [
            {
                "entity_id": e,
                "names": _spoken(hass, e),
                "assistants": [a for a in ASSISTANTS if _is_shared(hass, a, e)],
            }
            for e in entity_ids
        ],
        "sync": await _sync(hass, assistants, entity_ids, share),
    }
    if share and (same := _same_name(hass, entity_ids)):
        result["same_name_as"] = same
    return result, undo


def _is_shared(hass: HomeAssistant, assistant: str, entity_id: str) -> bool:
    try:
        settings = async_get_entity_settings(hass, entity_id)
    except HomeAssistantError:
        return False
    return bool(settings.get(ASSISTANTS[assistant], {}).get("should_expose"))


def _same_name(hass: HomeAssistant, entity_ids: list[str]) -> list[str]:
    """Return other shared entities that listen to the same name."""
    mine = {_spoken(hass, e)[0].lower() for e in entity_ids}
    others = set().union(*_shared(hass).values()) - set(entity_ids)
    return sorted(e for e in others if _spoken(hass, e)[0].lower() in mine)[:5]


async def _sync(
    hass: HomeAssistant, assistants: list[str], entity_ids: list[str], share: bool
) -> dict[str, str]:
    """Ask the assistants to look again, and say how that went."""
    client = _cloud(hass).client
    result = {}
    for assistant in assistants:
        try:
            async with asyncio.timeout(SYNC):
                if assistant == "alexa":
                    config = await client.get_alexa_config()
                    done = await config.async_sync_entities()
                else:
                    config = await client.get_google_config()
                    done = await config.async_sync_entities(config.agent_user_id) == 200
            if any(bool(config.should_expose(e)) != share for e in entity_ids):
                result[assistant] = "not changed: a filter in the YAML files decides this"
                continue
        except Exception as err:  # noqa: BLE001 - account problems of any kind
            _LOGGER.debug("Sync with %s failed: %s", assistant, type(err).__name__)
            done = False
        result[assistant] = "done" if done else f'not confirmed, so say: "{SAY[assistant]}"'
    return result


async def async_undo(hass: HomeAssistant, saved: dict[str, Any]) -> str:
    """Put the sharing and names back."""
    registry = er.async_get(hass)
    for before in saved["before"]:
        entity_id = before["entity_id"]
        entry = registry.async_get(entity_id)
        if entry is None and hass.states.get(entity_id) is None:
            continue
        if before["names"] is not None and entry:
            names = [er.COMPUTED_NAME if n is None else n for n in before["names"]]
            registry.async_update_entity(entity_id, aliases=names)
        for assistant, shared in before["shared"].items():
            async_expose_entity(hass, ASSISTANTS[assistant], entity_id, shared)
    return "The voice assistants are back to how it was. It can take a minute before they know."
