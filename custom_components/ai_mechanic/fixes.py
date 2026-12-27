"""The only changes Claude can make. Limits are enforced here, not by Claude."""

from __future__ import annotations

from collections.abc import Callable
import re
from typing import Any
import uuid

from homeassistant.components.automation.config import async_validate_config_item
from homeassistant.config import AUTOMATION_CONFIG_PATH
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util.file import write_utf8_file_atomic
from homeassistant.util.yaml import dump, load_yaml

from .const import PROTECTED_DOMAINS
from .scanner import RELOADABLE, entry_is_protected

PROTECTED = re.compile(r"(?<![a-z0-9])(lock|unlock|alarm_control_panel|alarm_\w+)(?![a-z0-9])", re.I)
# Actions that reach outside normal automations.
FORBIDDEN = re.compile(
    r"(?<![a-z0-9_])(?:(?:shell_command|python_script|pyscript|rest_command|hassio|"
    r"recorder|backup|command_line)\.|ai_mechanic\.(?!send_message(?!\w)))",
    re.I,
)
UPDATE_CAN_BACK_UP = 8


class FixError(HomeAssistantError):
    """A fix was refused or failed."""


async def reload_integration(hass: HomeAssistant, entry_id: str) -> str:
    """Reload a broken integration."""
    entry = hass.config_entries.async_get_entry(entry_id)
    if entry is None:
        raise FixError("That integration no longer exists.")
    if entry_is_protected(hass, entry):
        raise FixError("This integration has locks or alarms, which are off limits.")
    if entry.state not in RELOADABLE:
        raise FixError("This integration isn't stuck, so it was left alone.")
    await hass.config_entries.async_reload(entry_id)
    if entry.state is not ConfigEntryState.LOADED:
        raise FixError(f"{entry.title} still doesn't work: {entry.reason or 'no reason given'}")
    return f"{entry.title} was reloaded and works again."


async def reload_integrations(hass: HomeAssistant, entry_ids: list[str]) -> str:
    """Reload every broken connection of one problem."""
    worked, failed = [], []
    for entry_id in entry_ids:
        try:
            worked.append(await reload_integration(hass, entry_id))
        except HomeAssistantError as err:
            failed.append(str(err))
    if not worked:
        raise FixError("\n".join(failed) or "There is nothing to reload.")
    return "\n".join(worked + failed)


def _automation_id(hass: HomeAssistant, entity_id: str) -> str:
    entity = er.async_get(hass).async_get(entity_id)
    if entity is None or entity.domain != "automation":
        raise FixError("That automation wasn't found, or it has no ID.")
    return entity.unique_id


def _load(path: str) -> list[dict[str, Any]]:
    try:
        with open(path, encoding="utf-8") as file:
            raw = file.read()
    except FileNotFoundError as err:
        raise FixError("automations.yaml wasn't found.") from err
    if re.search(r"!(secret|include|env_var)", raw):
        raise FixError("automations.yaml uses !secret or !include, so it must be edited by hand.")
    return load_yaml(path) or []


def _find(data: list[dict[str, Any]], automation_id: str) -> int:
    for index, item in enumerate(data):
        if str(item.get("id")) == automation_id:
            return index
    raise FixError("This automation isn't in automations.yaml. It may be in a package: "
        "look with list_yaml and change it with edit_yaml.")


def _check_allowed(old: dict[str, Any], new: dict[str, Any]) -> None:
    if PROTECTED.search(dump(old)) or PROTECTED.search(dump(new)):
        raise FixError("This automation involves locks or alarms, which are off limits.")
    if FORBIDDEN.search(dump(new)):
        raise FixError("This change uses a system-level action, which is off limits.")


async def get_automation(hass: HomeAssistant, entity_id: str) -> dict[str, Any]:
    """Return an automation's configuration."""
    automation_id = _automation_id(hass, entity_id)
    data = await hass.async_add_executor_job(
        _load, hass.config.path(AUTOMATION_CONFIG_PATH)
    )
    return data[_find(data, automation_id)]


async def _edit(
    hass: HomeAssistant, change: Callable[[list[dict[str, Any]]], None]
) -> None:
    path = hass.config.path(AUTOMATION_CONFIG_PATH)

    def _save() -> None:
        data = _load(path)
        change(data)
        write_utf8_file_atomic(path, dump(data))

    await hass.async_add_executor_job(_save)
    await hass.services.async_call("automation", "reload", blocking=True)


async def _write(hass: HomeAssistant, automation_id: str, config: dict[str, Any]) -> None:
    def _replace(data: list[dict[str, Any]]) -> None:
        data[_find(data, automation_id)] = config

    await _edit(hass, _replace)


async def update_automation(
    hass: HomeAssistant, entity_id: str, new: dict[str, Any]
) -> dict[str, Any]:
    """Replace an automation. Returns what is needed to undo it."""
    automation_id = _automation_id(hass, entity_id)
    old = await get_automation(hass, entity_id)
    new = {**new, "id": automation_id}
    _check_allowed(old, new)
    try:
        await async_validate_config_item(hass, automation_id, new)
    except Exception as err:  # badly formed input can raise anything
        raise FixError(f"The new version isn't valid: {err}") from err
    await _write(hass, automation_id, new)
    state = hass.states.get(entity_id)
    if state is None or state.state == STATE_UNAVAILABLE:
        await _write(hass, automation_id, old)
        raise FixError("The new version didn't load, so the old one was put back.")
    return {"entity_id": entity_id, "config": old}


async def undo(hass: HomeAssistant, saved: dict[str, Any]) -> None:
    """Put the previous version of an automation back."""
    _check_allowed(saved["config"], saved["config"])
    await _write(hass, _automation_id(hass, saved["entity_id"]), saved["config"])


def _swap(value: Any, pattern: re.Pattern[str], new: str) -> Any:
    if isinstance(value, dict):
        return {k: _swap(v, pattern, new) for k, v in value.items()}
    if isinstance(value, list):
        return [_swap(v, pattern, new) for v in value]
    if isinstance(value, str):
        return pattern.sub(new, value)
    return value


async def replace_entity(
    hass: HomeAssistant, entity_id: str, old: str, new: str
) -> dict[str, Any]:
    """Replace one entity with another in an automation."""
    if hass.states.get(new) is None:
        raise FixError(f"{new} doesn't exist.")
    if old.split(".")[0] != new.split(".")[0] or new.split(".")[0] in PROTECTED_DOMAINS:
        raise FixError("The replacement has to be the same type of device.")
    config = await get_automation(hass, entity_id)
    changed = _swap(config, re.compile(rf"(?<![\w.]){re.escape(old)}(?!\w)"), new)
    if changed == config:
        raise FixError(f"{old} wasn't found in that automation.")
    return await update_automation(hass, entity_id, changed)


def check_update(hass: HomeAssistant, entity_id: str) -> None:
    """Raise if an update can't be installed."""
    state = hass.states.get(entity_id)
    if state is None or state.domain != "update" or state.state != STATE_ON:
        raise FixError("There is no such update waiting.")
    registry = er.async_get(hass)
    entity = registry.async_get(entity_id)
    if entity and entity.device_id and any(
        e.domain in PROTECTED_DOMAINS
        for e in er.async_entries_for_device(registry, entity.device_id)
    ):
        raise FixError("This update is for a lock or alarm, which is off limits.")


async def install_update(hass: HomeAssistant, entity_id: str) -> None:
    """Back up, then install one update."""
    check_update(hass, entity_id)
    data: dict[str, Any] = {"entity_id": entity_id}
    features = hass.states.get(entity_id).attributes.get("supported_features", 0)
    if features & UPDATE_CAN_BACK_UP:
        data["backup"] = True
    else:
        try:
            await hass.services.async_call("backup", "create_automatic", blocking=True)
        except Exception as err:
            raise FixError(
                "No backup could be made, so nothing was installed. "
                "Set up automatic backups in Settings > System > Backups."
            ) from err
    await hass.services.async_call("update", "install", data, blocking=True)


# Maintenance controls: only what a device itself marks as configuration or
# diagnostics, so never everyday controls such as "open garage".
CONTROL_DOMAINS = {"button", "select", "switch"}
DESTRUCTIVE = re.compile(
    r"factory|reset|erase|format|wipe|delete|remove|unpair|forget|leave|clear", re.I
)


def _controls(hass: HomeAssistant, device_id: str) -> list[er.RegistryEntry]:
    registry = er.async_get(hass)
    entities = er.async_entries_for_device(registry, device_id)
    if any(e.domain in PROTECTED_DOMAINS for e in entities):
        return []
    found = []
    for entity in entities:
        state = hass.states.get(entity.entity_id)
        names = " ".join(
            filter(
                None,
                (
                    entity.entity_id,
                    entity.name,
                    entity.original_name,
                    entity.translation_key,
                    state and state.name,
                ),
            )
        )
        if (
            entity.domain in CONTROL_DOMAINS
            and entity.entity_category is not None
            and state is not None
            and state.state != STATE_UNAVAILABLE
            and not DESTRUCTIVE.search(names)
            and not PROTECTED.search(names)
        ):
            found.append(entity)
    return found


def device_controls(hass: HomeAssistant, name: str) -> list[dict[str, Any]]:
    """Return devices matching a name, with their maintenance controls."""
    words = name.lower().split()
    if not words:
        raise FixError("Which device?")
    found = []
    for device in dr.async_get(hass).devices.values():
        device_name = device.name_by_user or device.name or ""
        if not all(w in device_name.lower() for w in words):
            continue
        controls = []
        for entity in _controls(hass, device.id):
            state = hass.states.get(entity.entity_id)
            control = {"entity_id": entity.entity_id, "name": state.name}
            if entity.domain == "select":
                control["now"] = state.state
                control["options"] = state.attributes.get("options", [])
            elif entity.domain == "switch":
                control["now"] = state.state
                control["options"] = ["on", "off"]
            controls.append(control)
        found.append({"device": device_name, "controls": controls})
        if len(found) == 5:
            break
    return found


async def use_control(hass: HomeAssistant, entity_id: str, option: str | None) -> str:
    """Use one maintenance control."""
    entity = er.async_get(hass).async_get(entity_id)
    if (
        entity is None
        or not entity.device_id
        or entity_id not in {e.entity_id for e in _controls(hass, entity.device_id)}
    ):
        raise FixError("That isn't a maintenance control that can be used.")
    state = hass.states.get(entity_id)
    data = {"entity_id": entity_id}
    if entity.domain == "button":
        service = "press"
    elif entity.domain == "switch":
        if option not in ("on", "off"):
            raise FixError("Choose on or off.")
        service = f"turn_{option}"
    else:
        options = state.attributes.get("options", [])
        if option not in options or DESTRUCTIVE.search(option):
            raise FixError(f"Choose one of: {', '.join(options)}.")
        service = "select_option"
        data["option"] = option
    await hass.services.async_call(entity.domain, service, data, blocking=True)
    return (
        f"Sent to the device: {state.name}. "
        "Home Assistant can't always see whether the device finished."
    )


# New automations. Their ID shows that they were made here, and only those can
# be removed.
OWN_ID = "ai_mechanic_"
ENTITY_ID = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")


def _targets(value: Any, inside: bool = False) -> set[str]:
    """Return the entities a configuration names directly."""
    if isinstance(value, dict):
        return {e for k, v in value.items() for e in _targets(v, k == "entity_id")}
    if isinstance(value, list):
        return {e for v in value for e in _targets(v, inside)}
    if inside and isinstance(value, str):
        return {e for e in re.split(r"\s*,\s*", value) if ENTITY_ID.fullmatch(e)}
    return set()


async def create_automation(
    hass: HomeAssistant, config: dict[str, Any]
) -> tuple[str, dict[str, Any]]:
    """Add an automation. Returns its entity ID and what is needed to undo it."""
    name = str(config.get("alias") or "").strip()
    if not name:
        raise FixError("The automation needs a name (alias).")
    if not (config.get("triggers") or config.get("trigger")):
        raise FixError("The automation needs a trigger.")
    automation_id = OWN_ID + uuid.uuid4().hex[:12]
    note = "Made by AI Mechanic."
    description = str(config.get("description") or "").strip()
    new = {
        **config,
        "id": automation_id,
        "alias": name,
        "description": f"{description} {note}".strip(),
    }
    _check_allowed({}, new)
    missing = sorted(
        e for e in _targets(new) if e != "all" and hass.states.get(e) is None
    )
    if missing:
        raise FixError(f"These don't exist: {', '.join(missing)}. Use find_entities.")
    try:
        await async_validate_config_item(hass, automation_id, new)
    except Exception as err:  # badly formed input can raise anything
        raise FixError(f"The automation isn't valid: {err}") from err

    await _edit(hass, lambda data: data.append(new))
    entity_id = er.async_get(hass).async_get_entity_id(
        "automation", "automation", automation_id
    )
    state = hass.states.get(entity_id) if entity_id else None
    if state is None or state.state == STATE_UNAVAILABLE:
        await _remove(hass, automation_id)
        raise FixError(
            "Home Assistant didn't load the automation, so it was taken out again."
        )
    return entity_id, {"kind": "automation", "id": automation_id}


async def _remove(hass: HomeAssistant, automation_id: str) -> None:
    if not automation_id.startswith(OWN_ID):
        raise FixError(
            "I can only remove automations that I made. Remove this one in Settings."
        )

    def _delete(data: list[dict[str, Any]]) -> None:
        data.pop(_find(data, automation_id))

    await _edit(hass, _delete)
    registry = er.async_get(hass)
    if entity_id := registry.async_get_entity_id(
        "automation", "automation", automation_id
    ):
        registry.async_remove(entity_id)


async def remove_automation(hass: HomeAssistant, entity_id: str) -> None:
    """Remove an automation that was made here."""
    await _remove(hass, _automation_id(hass, entity_id))


def own_automations(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Return the automations that were made here."""
    found = []
    for entity in er.async_get(hass).entities.values():
        if entity.domain != "automation" or not str(entity.unique_id).startswith(OWN_ID):
            continue
        if state := hass.states.get(entity.entity_id):
            found.append(
                {
                    "entity_id": entity.entity_id,
                    "name": state.name,
                    "state": state.state,
                    "last_triggered": state.attributes.get("last_triggered"),
                }
            )
    return found
