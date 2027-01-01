"""Finds problems in Home Assistant. Uses no AI."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from difflib import get_close_matches
from typing import Any

from homeassistant.components.automation import entities_in_automation
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry, ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
    translation,
)
from homeassistant.loader import IntegrationNotFound, async_get_integration
from homeassistant.util import dt as dt_util

from .const import (
    DOMAIN,
    OFFLINE_AFTER,
    PROTECTED_DOMAINS,
    REPOSITORY,
    SAFETY_CLASSES,
    URGENT_AFTER,
)

URGENT, HIGH, NORMAL, MINOR = 1, 2, 3, 4

BROKEN_STATES = {
    ConfigEntryState.SETUP_ERROR,
    ConfigEntryState.SETUP_RETRY,
    ConfigEntryState.MIGRATION_ERROR,
    ConfigEntryState.FAILED_UNLOAD,
}
RELOADABLE = {ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY}
# These say nothing about whether a device is reachable.
PASSIVE_DOMAINS = {"button", "event", "scene", "update"}


type Rules = list[dict[str, str]]

# What the user can ignore, and which kinds of problem that covers.
IGNORABLE = {
    "battery": {"battery"},
    "integration": {"integration", "sign_in"},
    "device_offline": {"device_offline", "devices_offline"},
    "automation": {
        "automation_invalid",
        "automation_missing_entity",
        "automation_failed",
    },
    "update": {"updates"},
    "repair": {"repair"},
    "log_errors": {"log_errors"},
    "notifications": {"notifications"},
    "container_update": {"container_update"},
}
# Batteries of phones and people, not of things in the house.
PHONE_PLATFORMS = {"mobile_app", "google_maps", "icloud", "life360", "owntracks"}


# After a switch goes on again, its lights need a moment to come back.
CONDITION_GRACE = 600


def active_rules(hass: HomeAssistant, rules: Rules) -> Rules:
    """Leave out the rules whose condition doesn't hold now."""
    return [r for r in rules if _holds(hass, r)]


def _holds(hass: HomeAssistant, rule: dict[str, str]) -> bool:
    if "entity_id" not in rule:
        return True
    if (state := hass.states.get(rule["entity_id"])) is None:
        return False
    if state.state.lower() == rule["state"].lower():
        return True
    return state.state != STATE_UNAVAILABLE and _age(state) < CONDITION_GRACE


def describe_rule(hass: HomeAssistant, rule: dict[str, str]) -> str:
    """Return a rule of the ignore list in words."""
    text = f"{rule['what']}: name contains '{rule['text']}'"
    if "entity_id" not in rule:
        return text
    state = hass.states.get(rule["entity_id"])
    now = f"now {state.state}" if state else "which no longer exists, so this does nothing"
    name = state.name if state else rule["entity_id"]
    return f"{text}, only while {name} is {rule['state']} ({now})"


def any_offline(hass: HomeAssistant, device_ids: list[str]) -> bool:
    """Return whether one of these devices is still offline."""
    registry = er.async_get(hass)
    for device_id in device_ids:
        states = [
            state
            for e in er.async_entries_for_device(registry, device_id)
            if e.domain not in PASSIVE_DOMAINS and (state := hass.states.get(e.entity_id))
        ]
        if states and all(s.state == STATE_UNAVAILABLE for s in states):
            return True
    return False


def is_ignored(rules: Rules, what: str, name: str) -> bool:
    """Return whether the user doesn't want to hear about this."""
    return any(
        r["what"] in (what, "any") and r["text"].lower() in name.lower()
        for r in rules
    )


def problem_ignored(rules: Rules, kind: str, title: str) -> bool:
    """Return whether a whole problem is ignored. Safety sensors never are."""
    return any(
        kind in kinds and is_ignored(rules, what, title)
        for what, kinds in IGNORABLE.items()
    )


@dataclass
class Problem:
    """One thing that is wrong."""

    id: str
    kind: str
    severity: int
    icon: str
    title: str
    details: dict[str, Any] = field(default_factory=dict)
    fix: str | None = None  # name of the tool that can fix it
    members: list[str] = field(default_factory=list)
    tell_when_fixed: bool = True

    @property
    def line(self) -> str:
        """Return the one-line version."""
        return f"{self.icon} {self.title}" + (" Fix it?" if self.fix else "")


def _age(state: State) -> float:
    return (dt_util.utcnow() - state.last_changed).total_seconds()


def entry_is_protected(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Return whether an integration provides locks or alarms."""
    return any(
        e.domain in PROTECTED_DOMAINS
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    )


def _device_name(hass: HomeAssistant, entity: er.RegistryEntry | None) -> str | None:
    if entity and entity.device_id:
        device = dr.async_get(hass).async_get(entity.device_id)
        if device:
            return device.name_by_user or device.name
    return None


def find_urgent(hass: HomeAssistant) -> list[Problem]:
    """Find safety sensors that stopped working."""
    registry = er.async_get(hass)
    found = []
    for state in hass.states.async_all("binary_sensor"):
        entity = registry.async_get(state.entity_id)
        device_class = state.attributes.get("device_class") or (
            entity and (entity.device_class or entity.original_device_class)
        )
        if (
            device_class in SAFETY_CLASSES
            and state.state == STATE_UNAVAILABLE
            and _age(state) >= URGENT_AFTER
        ):
            found.append(
                Problem(
                    f"safety:{state.entity_id}",
                    "safety",
                    URGENT,
                    "🚨",
                    f"{_device_name(hass, entity) or state.name} is offline, so it "
                    "can't warn you. Check its battery and power.",
                    {"entity_id": state.entity_id, "sensor_type": device_class},
                )
            )
    return found


async def _integrations(hass: HomeAssistant, rules: Rules) -> list[Problem]:
    """Find connections that don't work, as one problem per integration."""
    reauth = {
        flow["context"].get("entry_id")
        for flow in hass.config_entries.flow.async_progress()
        if flow["context"].get("source") == SOURCE_REAUTH
    }
    found = []
    broken: dict[str, list[ConfigEntry]] = defaultdict(list)
    names: dict[str, str] = {}
    needs_bluetooth: set[str] = set()
    for entry in hass.config_entries.async_entries(
        include_ignore=False, include_disabled=False
    ):
        if entry.domain == DOMAIN:
            continue
        if entry.entry_id not in reauth and entry.state not in BROKEN_STATES:
            continue
        if entry.domain not in names:
            names[entry.domain] = entry.domain
            try:
                integration = await async_get_integration(hass, entry.domain)
                names[entry.domain] = integration.name
                if "bluetooth_adapters" in integration.dependencies:
                    needs_bluetooth.add(entry.domain)
            except IntegrationNotFound:
                pass
        if entry.entry_id in reauth:
            found.append(
                Problem(
                    f"reauth:{entry.entry_id}",
                    "sign_in",
                    HIGH,
                    "🔑",
                    f"{_connection_name(entry, names)} needs you to sign in again.",
                    {"integrations": [entry.domain]},
                )
            )
        elif not is_ignored(
            rules, "integration", f"{names[entry.domain]} {entry.title}"
        ):
            broken[entry.domain].append(entry)

    # A broken Bluetooth adapter can take many devices down with it.
    if adapters := broken.pop("bluetooth", None):
        others = [e for d in needs_bluetooth for e in broken.pop(d, [])]
        title = f"Bluetooth adapter {adapters[0].title} isn't working."
        if others:
            count = len({e.title for e in others})
            title = title[:-1] + (
                f", and neither {'is' if count == 1 else 'are'} {count} "
                f"Bluetooth device{'' if count == 1 else 's'}."
            )
        found.append(_broken_problem(hass, "bluetooth", title, adapters + others, names))
    for domain, entries in broken.items():
        title = (
            f"{_connection_name(entries[0], names)} isn't working."
            if len(entries) == 1
            else f"{names[domain]}: {len(entries)} connections aren't working."
        )
        found.append(_broken_problem(hass, f"entries:{domain}", title, entries, names))
    return found


def _connection_name(entry: ConfigEntry, names: dict[str, str]) -> str:
    name = names[entry.domain]
    if name.lower() in entry.title.lower():
        return entry.title
    return f"{name} ({entry.title})"


def _broken_problem(
    hass: HomeAssistant,
    problem_id: str,
    title: str,
    entries: list[ConfigEntry],
    names: dict[str, str],
) -> Problem:
    can_reload = [
        e.entry_id
        for e in entries
        if e.state in RELOADABLE and not entry_is_protected(hass, e)
    ]
    return Problem(
        problem_id,
        "integration",
        HIGH,
        "🔧",
        title,
        {
            "integrations": sorted({e.domain for e in entries}),
            "connections": [
                {
                    "name": e.title,
                    "integration": names[e.domain],
                    "state": e.state.value,
                    "reason": e.reason,
                }
                for e in entries
            ],
            "can_reload": can_reload,
            # Home Assistant keeps retrying the others by itself.
            "stuck": [
                e.entry_id
                for e in entries
                if e.entry_id in can_reload and e.state is ConfigEntryState.SETUP_ERROR
            ],
        },
        fix="reload_integration" if can_reload else None,
        members=sorted(e.entry_id for e in entries),
    )


def _automations(hass: HomeAssistant) -> list[Problem]:
    registry = er.async_get(hass)
    found = []
    for state in hass.states.async_all("automation"):
        if state.attributes.get("restored") or state.state == STATE_OFF:
            continue
        entity_id = state.entity_id
        if state.state == STATE_UNAVAILABLE:
            found.append(
                Problem(
                    f"automation:{entity_id}",
                    "automation_invalid",
                    HIGH,
                    "🔧",
                    f'"{state.name}" has a mistake and can\'t run.',
                    {"entity_id": entity_id},
                    fix="update_automation",
                )
            )
            continue
        missing = sorted(
            e
            for e in entities_in_automation(hass, entity_id)
            if "." in e and not hass.states.get(e) and not registry.async_get(e)
        )
        if missing:
            suggestions = {}
            for gone in missing:
                domain = gone.split(".")[0]
                suggestions[gone] = get_close_matches(
                    gone, hass.states.async_entity_ids(domain), n=3, cutoff=0.6
                )
            what = "something" if len(missing) == 1 else f"{len(missing)} things"
            found.append(
                Problem(
                    f"missing:{entity_id}",
                    "automation_missing_entity",
                    HIGH,
                    "🔧",
                    f'"{state.name}" uses {what} that no longer exists.'
                    if len(missing) == 1
                    else f'"{state.name}" uses {what} that no longer exist.',
                    {
                        "entity_id": entity_id,
                        "missing": missing,
                        "similar_names": suggestions,
                    },
                    fix="replace_entity",
                    members=missing,
                )
            )
            continue
        if error := _last_run_error(hass, registry.async_get(entity_id)):
            found.append(
                Problem(
                    f"failed:{entity_id}",
                    "automation_failed",
                    NORMAL,
                    "🔧",
                    f'"{state.name}" failed the last time it ran.',
                    {"entity_id": entity_id, "error": error},
                    fix="update_automation",
                )
            )
    return found


def _last_run_error(hass: HomeAssistant, entity: er.RegistryEntry | None) -> str | None:
    if entity is None:
        return None
    bucket = hass.data.get("trace", {}).get(f"automation.{entity.unique_id}")
    runs = getattr(bucket, "runs", bucket)
    if not runs:
        return None
    return list(runs.values())[-1].as_short_dict().get("error")


def _devices(
    hass: HomeAssistant, skip_devices: set[str], rules: Rules
) -> list[Problem]:
    registry, devices = er.async_get(hass), dr.async_get(hass)
    states: dict[str, list[State]] = defaultdict(list)
    entries: dict[str, str] = {}
    for entity in registry.entities.values():
        if (
            not entity.device_id
            or entity.device_id in skip_devices
            or entity.domain in PASSIVE_DOMAINS
            or entity.platform in PHONE_PLATFORMS
        ):
            continue
        entry = entity.config_entry_id and hass.config_entries.async_get_entry(
            entity.config_entry_id
        )
        if not entry or entry.state is not ConfigEntryState.LOADED:
            continue
        state = hass.states.get(entity.entity_id)
        if state and not state.attributes.get("restored"):
            states[entity.device_id].append(state)
            entries[entity.device_id] = entry.entry_id

    def name(device_id: str) -> str:
        device = devices.async_get(device_id)
        return (device and (device.name_by_user or device.name)) or "A device"

    offline: dict[str, list[str]] = defaultdict(list)
    for device_id, device_states in states.items():
        if not is_ignored(rules, "device_offline", name(device_id)) and all(
            s.state == STATE_UNAVAILABLE and _age(s) >= OFFLINE_AFTER
            for s in device_states
        ):
            offline[entries[device_id]].append(device_id)

    found = []
    for entry_id, ids in offline.items():
        if len(ids) > 3:
            title = hass.config_entries.async_get_entry(entry_id).title
            found.append(
                Problem(
                    f"offline_group:{entry_id}",
                    "devices_offline",
                    HIGH,
                    "🔌",
                    f"{len(ids)} {title} devices are offline.",
                    {"devices": sorted(name(i) for i in ids)},
                    members=sorted(ids),
                )
            )
            continue
        found.extend(
            Problem(
                f"offline:{i}",
                "device_offline",
                NORMAL,
                "🔌",
                f"{name(i)} is offline. Check its power or battery.",
                {"entities": [s.entity_id for s in states[i]]},
            )
            for i in ids
        )
    return found


def _batteries(hass: HomeAssistant, threshold: int) -> list[Problem]:
    registry = er.async_get(hass)
    found: dict[str, Problem] = {}
    for state in hass.states.async_all(("sensor", "binary_sensor")):
        if state.attributes.get("device_class") != "battery":
            continue
        entity = registry.async_get(state.entity_id)
        if entity and entity.platform in PHONE_PLATFORMS:
            continue
        level = None
        if state.domain == "sensor":
            try:
                level = float(state.state)
            except ValueError:
                continue
            if not level <= threshold:
                continue
        elif state.state != STATE_ON:
            continue
        name = _device_name(hass, entity) or state.name
        key = (entity and entity.device_id) or state.entity_id
        amount = "" if level is None else f" ({level:.0f}%)"
        if key in found and level is None:
            continue
        found[key] = Problem(
            f"battery:{key}",
            "battery",
            HIGH if level is not None and level <= 5 else NORMAL,
            "🔋",
            f"{name} needs a new or charged battery{amount}.",
            {"entity_id": state.entity_id, "level": level},
        )
    return list(found.values())


def is_own_update(state: State) -> bool:
    """Return whether this is the Marketplace's update for AI Mechanic."""
    url = str(state.attributes.get("release_url") or "")
    return f"{url}/".startswith(f"https://github.com/{REPOSITORY}/")


def _updates(hass: HomeAssistant, rules: Rules) -> list[Problem]:
    waiting = {
        s.entity_id: {
            "name": s.attributes.get("title") or s.name,
            "installed": s.attributes.get("installed_version"),
            "latest": s.attributes.get("latest_version"),
        }
        for s in hass.states.async_all("update")
        if s.state == STATE_ON
        and not is_own_update(s)  # updates itself
        and not is_ignored(
            rules, "update", f"{s.attributes.get('title') or ''} {s.name}"
        )
    }
    if not waiting:
        return []
    names = [w["name"] for w in waiting.values()]
    title = (
        f"There is an update for {names[0]}."
        if len(names) == 1
        else f"{len(names)} updates are waiting."
    )
    return [
        Problem(
            "updates",
            "updates",
            MINOR,
            "⬆️",
            title,
            {"updates": waiting},
            fix="install_update",
            members=sorted(f"{e}@{w['latest']}" for e, w in waiting.items()),
            tell_when_fixed=False,
        )
    ]


async def _repairs(hass: HomeAssistant) -> list[Problem]:
    issues = [
        i
        for i in ir.async_get(hass).issues.values()
        if i.active and not i.dismissed_version and DOMAIN not in (i.domain, i.issue_domain)
    ]
    if not issues:
        return []
    texts = await translation.async_get_translations(
        hass, "en", "issues", {i.issue_domain or i.domain for i in issues}
    )
    found = []
    for issue in issues:
        domain = issue.issue_domain or issue.domain
        base = f"component.{domain}.issues.{issue.translation_key}"
        title = texts.get(f"{base}.title") or f"{domain}: {issue.issue_id}"
        description = texts.get(f"{base}.description")
        for key, value in (issue.translation_placeholders or {}).items():
            title = title.replace(f"{{{key}}}", str(value))
            if description:
                description = description.replace(f"{{{key}}}", str(value))
        found.append(
            Problem(
                f"repair:{issue.domain}:{issue.issue_id}",
                "repair",
                HIGH if issue.severity in ("critical", "error") else NORMAL,
                "🛠️",
                f"{title.rstrip('.')}. See Settings > Repairs.",
                {
                    "integration": domain,
                    "description": description,
                    "learn_more": issue.learn_more_url,
                },
            )
        )
    return found


def _notifications(hass: HomeAssistant) -> list[Problem]:
    # Imported here, because that module needs this package to be loaded first.
    from .notifications import OWN_TITLE, SECURITY, current

    found = []
    waiting = [n for n in current(hass) if n["title"] != OWN_TITLE]
    if security := [n for n in waiting if n["id"] in SECURITY]:
        found.append(
            Problem(
                "login_warning",
                "login_warning",
                NORMAL,
                "🔐",
                "Home Assistant warns about a failed login. Was that you?",
                {"notifications": security},
                members=[f"{n['id']}@{n['created']}" for n in security],
                tell_when_fixed=False,
            )
        )
    if others := [n for n in waiting if n["id"] not in SECURITY]:
        count = len(others)
        found.append(
            Problem(
                "notifications",
                "notifications",
                MINOR,
                "🔔",
                f'There is a notification: "{others[0]["title"][:60]}".'
                if count == 1
                else f"{count} notifications are waiting in Home Assistant.",
                {"titles": [n["title"] for n in others[:40]]},
                members=[n["id"] for n in others],
                tell_when_fixed=False,
            )
        )
    return found


def _log_errors(hass: HomeAssistant, skip_domains: set[str]) -> list[Problem]:
    handler = hass.data.get("system_log")
    if not handler:
        return []
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in handler.records.to_list():
        if record["level"] not in ("ERROR", "CRITICAL"):
            continue
        parts = record["name"].split(".")
        source = (
            parts[2]
            if parts[:2] in (["homeassistant", "components"],) and len(parts) > 2
            else parts[1]
            if parts[0] == "custom_components" and len(parts) > 1
            else record["name"]
        )
        if source not in skip_domains and source != DOMAIN:
            groups[source].append(record)
    found = []
    for source, records in groups.items():
        count = sum(r["count"] for r in records)
        found.append(
            Problem(
                f"log:{source}",
                "log_errors",
                MINOR,
                "🔎",
                f"{source} logged {count} error{'s' if count != 1 else ''}.",
                {
                    "errors": [
                        {
                            "message": str(r["message"][-1])[:500],
                            "source": f"{r['source'][0]}:{r['source'][1]}",
                            "count": r["count"],
                            "exception": str(r["exception"])[-800:],
                        }
                        for r in records[:5]
                    ]
                },
                tell_when_fixed=False,
            )
        )
    return found


# Within the same severity: things that need hands first.
KIND_ORDER = ["battery", "devices_offline", "sign_in", "integration"]


async def async_scan(
    hass: HomeAssistant, battery_threshold: int, rules: Rules | None = None
) -> list[Problem]:
    """Return every current problem, most important first."""
    rules = rules or []
    registry = er.async_get(hass)
    urgent = find_urgent(hass)
    unsafe_devices = {
        entity.device_id
        for p in urgent
        if (entity := registry.async_get(p.details["entity_id"])) and entity.device_id
    }
    integrations = await _integrations(hass, rules)
    problems = [
        *integrations,
        *_automations(hass),
        *_devices(hass, unsafe_devices, rules),
        *_batteries(hass, battery_threshold),
        *_updates(hass, rules),
        *await _repairs(hass),
        *_notifications(hass),
        *_log_errors(hass, {d for p in integrations for d in p.details["integrations"]}),
    ]
    problems = urgent + [
        p for p in problems if not problem_ignored(rules, p.kind, p.title)
    ]
    return sorted(
        problems,
        key=lambda p: (
            p.severity,
            KIND_ORDER.index(p.kind) if p.kind in KIND_ORDER else len(KIND_ORDER),
        ),
    )
