"""Switch a plug, light or helper, for a test that the user approved.

After "off and on again" the device always has to end up on. What still has to
be switched on is stored first, so a restart in the middle doesn't leave it off.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
import re
import time
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .const import DOMAIN, PROTECTED_DOMAINS
from .fixes import PROTECTED, FixError

if TYPE_CHECKING:
    from .mechanic import Mechanic

_LOGGER = logging.getLogger(__name__)
KINDS = {"switch", "light", "input_boolean"}
ACTIONS = {"off", "on", "off_on"}
# Opens the home, or makes a lot of noise. "Outdoor" and "gateway" are fine.
OPENS = re.compile(
    r"(?<![a-z])(?:door|gate|opener|deur|voordeur|poort|slot|lock|alarm|siren|sirene)(?![a-z])", re.I
)
# Without these, Home Assistant can't be reached to switch them on again.
KEEPS_US_RUNNING = re.compile(
    r"router|modem|(?<![a-z])(?:mesh|nas|server|homeserver|proxmox|gateway|ups|access[ _]?point|"
    r"mini[ _]?pc|network|netwerk|home[ _]?assistant|hknight\w*)(?![a-z])", re.I
)
MAX_SECONDS = 600
AT_ONCE = 20  # longer than this, the result comes as a message
CONFIRM = 8  # seconds for a device to report its new state
SETTLE = 3  # seconds for automations to start
CALL = 15
RETRY = (0, 5, 15, 30, 60)


def _names(hass: HomeAssistant, state: State) -> str:
    """Return every name of an entity, its device and the members of a group."""
    entity = er.async_get(hass).async_get(state.entity_id)
    names = [state.entity_id, state.name, entity and entity.original_name]
    members = state.attributes.get("entity_id")
    for member in members if isinstance(members, (list, tuple)) else []:
        other = hass.states.get(str(member))
        names += [str(member), other and other.name]
    return " ".join(str(n) for n in names if n).replace("_", " ")


def check(hass: HomeAssistant, entity_id: str, action: str) -> State:
    """Refuse what could open the home, or couldn't be switched on again."""
    if action not in ACTIONS:
        raise FixError("Choose off, on or off_on.")
    state = hass.states.get(entity_id)
    if state is None or state.domain not in KINDS:
        raise FixError("Only a switch, light or input_boolean. Use find_entities.")
    registry = er.async_get(hass)
    entity = registry.async_get(entity_id)
    if entity and entity.device_id and any(
        e.domain in PROTECTED_DOMAINS
        for e in er.async_entries_for_device(registry, entity.device_id)
    ):
        raise FixError("This device has a lock or alarm, which is off limits.")
    names = _names(hass, state)
    if PROTECTED.search(names) or (state.domain != "light" and OPENS.search(names)):
        raise FixError("Doors, gates, locks, alarms and sirens are off limits.")
    if action != "on" and state.domain != "light" and KEEPS_US_RUNNING.search(names):
        raise FixError("Home Assistant or the network may need this, so it stays on.")
    if entity and entity.entity_category is not None:
        raise FixError("This is a setting of the device. Use device_controls and use_control.")
    if state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        raise FixError(f"{state.name} can't be reached right now.")
    if action == "off_on" and state.state != STATE_ON:
        raise FixError(f"{state.name} is already off. Use on, if the user wants that.")
    return state


async def _turn(hass: HomeAssistant, entity_id: str, to: str) -> bool:
    """Switch, and return whether the device says that it happened."""
    try:
        async with asyncio.timeout(CALL):
            await hass.services.async_call(
                entity_id.split(".")[0], f"turn_{to}", {"entity_id": entity_id}, blocking=True
            )
    except Exception as err:  # noqa: BLE001 - integrations raise anything
        _LOGGER.debug("Switching failed: %s", type(err).__name__)
    until = time.monotonic() + CONFIRM
    while (state := hass.states.get(entity_id)) is None or state.state != to:
        if time.monotonic() > until:
            return False
        await asyncio.sleep(0.2)
    return True


async def _back_on(hass: HomeAssistant, mechanic: Mechanic, entity_id: str) -> bool:
    """Switch it on again, and don't give up easily."""
    for pause in RETRY:
        await asyncio.sleep(pause)
        if await _turn(hass, entity_id, STATE_ON):
            await mechanic.async_switch_back(None)
            return True
    await mechanic.async_switch_back(None)
    state = hass.states.get(entity_id)
    await hass.data.get(DOMAIN, mechanic).async_tell(
        f"⚠️ {state.name if state else entity_id} didn't come back on after the test. "
        "Please switch it on yourself."
    )
    return False


def _ran_since(hass: HomeAssistant, start: datetime) -> list[str]:
    return sorted(
        s.name
        for s in hass.states.async_all("automation")
        if isinstance(at := s.attributes.get("last_triggered"), datetime) and at >= start
    )[:15]


async def async_switch(
    hass: HomeAssistant, mechanic: Mechanic, entity_id: str, action: str, seconds: int
) -> dict[str, Any] | str:
    """Switch a device, and say what happened."""
    state = check(hass, entity_id, action)
    if not 1 <= seconds <= MAX_SECONDS:
        raise FixError(f"Choose 1 to {MAX_SECONDS} seconds.")
    if mechanic.switching or mechanic.stored["switch_back"]:
        raise FixError("Another test is still running. Try again in a moment.")
    mechanic.switching = True
    later = action == "off_on" and seconds > AT_ONCE
    # Not tied to this request or entry: it has to finish, whatever happens there.
    task = hass.async_create_background_task(
        _run(hass, mechanic, state, action, seconds, later), "ai_mechanic switch test"
    )
    if later:
        return (
            f"Started. {state.name} comes back on after {seconds} seconds, and Home Assistant "
            "sends a message then. Don't wait for it."
        )
    return await asyncio.shield(task)


async def _run(
    hass: HomeAssistant, mechanic: Mechanic, state: State, action: str, seconds: int, later: bool
) -> dict[str, Any]:
    entity_id, start = state.entity_id, dt_util.utcnow()
    result: dict[str, Any] = {"name": state.name, "before": state.state}
    try:
        if action == "off_on":
            await mechanic.async_switch_back(entity_id)
            try:
                result["went_off"] = await _turn(hass, entity_id, STATE_OFF)
                await asyncio.sleep(seconds)
            finally:
                result["came_back_on"] = await _back_on(hass, mechanic, entity_id)
        else:
            result["worked"] = await _turn(hass, entity_id, action)
        await asyncio.sleep(SETTLE)
    finally:
        mechanic.switching = False
    now = hass.states.get(entity_id)
    result["now"] = now.state if now else "gone"
    result["automations_that_ran"] = _ran_since(hass, start)
    result["started"] = dt_util.as_local(start).isoformat(timespec="seconds")
    if later and result.get("came_back_on"):
        ran = ", ".join(result["automations_that_ran"]) or "none"
        await hass.data.get(DOMAIN, mechanic).async_tell(
            f"✅ {state.name} was off for {seconds} seconds and is on again. "
            f"Automations that ran: {ran}. Ask me to check the result."
        )
    return result


async def async_finish(hass: HomeAssistant, mechanic: Mechanic, entity_id: str) -> None:
    """Home Assistant restarted in the middle of a test: switch it on after all."""
    for _ in range(60):
        state = hass.states.get(entity_id)
        if hass.is_running and state and state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            break
        await asyncio.sleep(5)
    if await _back_on(hass, mechanic, entity_id):
        await mechanic.async_tell(
            f"✅ A test was interrupted. {hass.states.get(entity_id).name} is on again."
        )
