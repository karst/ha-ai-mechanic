"""What an entity did before now. Read-only."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any

from homeassistant.components.recorder import get_instance, history
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .dashboards import PRIVATE_DOMAINS
from .fixes import FixError

MAX_HOURS = 240
SHOWN = 60
FETCHED = 2000
SIBLINGS = 20
JUST_STARTED = timedelta(minutes=5)


def _time(moment: Any) -> str:
    return dt_util.as_local(moment).strftime("%Y-%m-%d %H:%M:%S")


def _siblings(hass: HomeAssistant, entity_id: str) -> list[dict[str, str]]:
    """Return the rest of the device: a battery or signal sensor says a lot."""
    registry = er.async_get(hass)
    entity = registry.async_get(entity_id)
    if entity is None or not entity.device_id:
        return []
    found = []
    for other in er.async_entries_for_device(registry, entity.device_id):
        state = hass.states.get(other.entity_id)
        if other.entity_id == entity_id or state is None or other.domain in PRIVATE_DOMAINS:
            continue
        found.append(
            {
                "entity_id": other.entity_id,
                "state": state.state[:80],
                "last_changed": _time(state.last_changed),
            }
        )
    return found[:SIBLINGS]


async def async_history(
    hass: HomeAssistant, entity_id: str, hours: int | None
) -> dict[str, Any]:
    """Return the changes of one entity, newest first."""
    entity_id = entity_id.strip().lower()
    if entity_id.split(".")[0] in PRIVATE_DOMAINS:
        raise FixError("Locks, alarms and where people are stay off limits.")
    state = hass.states.get(entity_id)
    if state is None:
        raise FixError("There is no such entity. Use find_entities.")
    hours = min(max(hours or 24, 1), MAX_HOURS)
    result: dict[str, Any] = {
        "entity_id": entity_id,
        "now": _time(dt_util.utcnow()),
        "state": state.state[:200],
        "last_changed": _time(state.last_changed),
        "last_reported": _time(state.last_reported),
    }
    if triggered := state.attributes.get("last_triggered"):
        result["last_triggered"] = str(triggered)

    recorder = None
    try:
        recorder = get_instance(hass)
        started = recorder.recorder_runs_manager.recording_start
        result["home_assistant_started"] = _time(started)
        if state.last_changed - started < JUST_STARTED:
            result["last_changed_note"] = (
                "This is when Home Assistant started, not when it really changed."
            )
    except Exception:  # noqa: BLE001 - it works without, or is still starting
        pass
    result["same_device"] = _siblings(hass, entity_id)

    allowed = getattr(recorder, "entity_filter", None)
    if recorder is None or (allowed is not None and not allowed(entity_id)):
        result["recorded"] = False
        result["recorded_note"] = (
            "Home Assistant doesn't keep the history of this entity, because of the "
            "recorder settings. So nothing is known about earlier changes. That does "
            "not mean that nothing happened."
        )
        return result

    result["recorded"] = True
    end = dt_util.utcnow()

    def _load() -> list[State]:
        return history.state_changes_during_period(
            hass,
            end - timedelta(hours=hours),
            end,
            entity_id,
            no_attributes=True,
            descending=True,
            limit=FETCHED,
            include_start_time_state=False,
        ).get(entity_id, [])

    try:
        changes = await recorder.async_add_executor_job(_load)
    except Exception as err:  # noqa: BLE001
        raise FixError(f"The history can't be read ({type(err).__name__}).") from err
    result["period_hours"] = hours
    result["number_of_changes"] = (
        f"more than {FETCHED}" if len(changes) >= FETCHED else len(changes)
    )
    counts = Counter(c.state for c in changes)
    if 0 < len(counts) <= 8:
        result["count_per_state"] = dict(counts)
    result["changes"] = [
        {"at": _time(c.last_changed), "state": c.state[:80]} for c in changes[:SHOWN]
    ]
    if len(changes) > SHOWN:
        result["note"] = f"Only the newest {SHOWN} are shown."
    return result
