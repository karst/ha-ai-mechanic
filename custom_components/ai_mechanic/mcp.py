"""The small set of tools Claude gets, served over MCP.

This uses its own key, so Claude never holds a Home Assistant login.
"""

from __future__ import annotations

import hmac
from http import HTTPStatus
import json
import logging
from pathlib import Path
from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import (
    bans,
    container_control,
    containers,
    dashboards,
    fixes,
    image_updates,
    installer,
    notifications,
    switching,
    voice,
    yaml_files,
)
from .bluetooth_host import async_diagnose
from .changelog import CHANGES
from .discovery import async_find_devices
from .entity_history import async_history
from .const import CONF_KEY, MAX_LINES, VERSION
from .mechanic import Mechanic
from .memory import describe_action
from .requests import make_request
from .scanner import IGNORABLE, describe_rule

_LOGGER = logging.getLogger(__name__)
PROTOCOLS = ("2025-06-18", "2025-03-26", "2025-11-25")

NUMBER = {"number": {"type": "integer", "description": "Number from the last list"}}
REPOSITORY_NAME = {
    "repository": {"type": "string", "description": "owner/name, as on GitHub"}
}
AUTOMATION = {
    "entity_id": {"type": "string", "description": "For example automation.hall_lights"}
}


ALL = {
    "all": {
        "type": "boolean",
        "description": "Only true if the user asks for the full list or the rest",
    }
}


def _tool(
    name: str,
    description: str,
    properties: dict,
    read_only: bool = False,
    optional: dict | None = None,
) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": {**properties, **(optional or {})},
            "required": list(properties),
        },
        "annotations": {"readOnlyHint": read_only},
    }


TOOLS = [
    _tool(
        "scan",
        "Scan now. Returns the five most important problems, with new numbers.",
        {},
        True,
        ALL,
    ),
    _tool(
        "last_list",
        "The problems from the last message the user got, with the same numbers. "
        "Use this when the user mentions a number.",
        {},
        True,
        ALL,
    ),
    _tool("details", "Technical details of one problem.", NUMBER, True),
    _tool("get_automation", "Read one automation.", AUTOMATION, True),
    _tool("reload_integration", "Small fix: reload an integration that isn't working.", NUMBER),
    _tool(
        "replace_entity",
        "Replace a missing entity in an automation.",
        {**AUTOMATION, "old": {"type": "string"}, "new": {"type": "string"}},
    ),
    _tool(
        "update_automation",
        "Replace an automation with a corrected version. Send the complete configuration.",
        {
            "summary": {"type": "string", "description": "What changes, in one plain sentence"},
            **AUTOMATION,
            "config": {"type": "object"},
        },
    ),
    _tool(
        "updates",
        "What updates are waiting, and how far a running update or backup is. Also says what "
        "keeps new ones from starting.",
        {},
        True,
    ),
    _tool(
        "install_update",
        "Make a backup and install one update. For more than one, use install_updates.",
        {"entity_id": {"type": "string", "description": "For example update.home_assistant_core_update"}},
    ),
    _tool(
        "install_updates",
        "Make one backup and install these updates one after another, also if one of them "
        "fails. One message at the end.",
        {
            "summary": {
                "type": "string",
                "description": "Which updates, by name, and whether there is a backup",
            },
            "entity_ids": {"type": "array", "items": {"type": "string"}},
        },
        optional={
            "backup": {
                "type": "boolean",
                "description": "True by default. False only if the user asks for that",
            }
        },
    ),
    _tool(
        "stop_updates",
        "Start no more updates from the running list, and stop waiting for the current one.",
        {},
    ),
    _tool(
        "find_integration",
        "Search the custom integrations that the Marketplace knows, by name or device.",
        {"search": {"type": "string"}},
        True,
    ),
    _tool(
        "check_integration",
        "Download an integration from GitHub and look for harmful code. Needed before "
        "installing one that isn't in the Marketplace's list. Installs nothing.",
        REPOSITORY_NAME,
        True,
    ),
    _tool(
        "read_integration_code",
        "Read a file of the integration that check_integration looked at, 250 lines at a time.",
        {
            **REPOSITORY_NAME,
            "file": {"type": "string", "description": "Exact name from check_integration"},
        },
        True,
        {"start": {"type": "integer", "description": "First line, 1 by default"}},
    ),
    _tool(
        "install_integration",
        "Make a backup and install one custom integration.",
        REPOSITORY_NAME,
        False,
        {
            "outside_marketplace": {
                "type": "boolean",
                "description": "True if it isn't in the Marketplace's own list",
            },
            "code_check": {
                "type": "string",
                "description": "Outside the list: in one or two sentences for the user, what "
                "you found in the code and what you couldn't check",
            },
        },
    ),
    _tool(
        "ignore",
        "Stop reporting something the user doesn't want to hear about. "
        "Leak, smoke, gas and CO sensors can't be ignored.",
        {
            "what": {"type": "string", "enum": [*IGNORABLE, "any"]},
            "text": {
                "type": "string",
                "description": "Part of the name to ignore, for example Google Maps",
            },
        },
        optional={
            "while_entity": {
                "type": "string",
                "description": "Only ignore while this entity has the state while_state, "
                "for example light.studio_switch",
            },
            "while_state": {"type": "string", "description": "For example off"},
        },
    ),
    _tool("ignored", "Show the ignore list, numbered.", {}, True),
    _tool(
        "unignore",
        "Report something again.",
        {"number": {"type": "integer", "description": "Number from the ignore list"}},
    ),
    _tool(
        "device_controls",
        "Look up a device's maintenance controls, such as calibrate, restart or identify.",
        {"name": {"type": "string", "description": "Name of the device, or part of it"}},
        True,
    ),
    _tool(
        "use_control",
        "Use one maintenance control found with device_controls.",
        {
            "summary": {"type": "string", "description": "What it does, in one plain sentence"},
            "entity_id": {"type": "string"},
        },
        optional={"option": {"type": "string", "description": "For a select or switch"}},
    ),
    _tool(
        "switch_device",
        "Switch a switch, light or input_boolean off, on, or off and on again, for example "
        "to test an automation. Says which automations ran.",
        {
            "summary": {
                "type": "string",
                "description": "What goes off or on, for how long, and what loses power",
            },
            "entity_id": {"type": "string"},
            "action": {"type": "string", "enum": ["off", "on", "off_on"]},
        },
        optional={
            "seconds": {
                "type": "integer",
                "description": "For off_on: how long it stays off, 5 by default, at most 600",
            }
        },
    ),
    _tool(
        "voice_devices",
        "List what Alexa and Google can see through Home Assistant Cloud, with the names "
        "they listen to.",
        {},
        True,
        {"search": {"type": "string", "description": "Part of a name"}},
    ),
    _tool(
        "share_with_voice",
        "Share entities with Alexa or Google, or stop sharing them, and let the assistants "
        "look again. No locks, alarms, doors or gates.",
        {
            "summary": {"type": "string", "description": "What changes, in one plain sentence"},
            "entity_ids": {"type": "array", "items": {"type": "string"}},
            "assistants": {
                "type": "array",
                "items": {"type": "string", "enum": [*voice.ASSISTANTS]},
            },
            "share": {"type": "boolean", "description": "False to remove them"},
        },
        optional={
            "names": {
                "type": "array",
                "items": {"type": "string"},
                "description": "What the user wants to say, for one entity. The first is "
                "the main name, and the only one Alexa uses. Other names are kept",
            }
        },
    ),
    _tool(
        "banned_addresses",
        "List the IP addresses that Home Assistant banned after wrong logins, with the time.",
        {},
        True,
    ),
    _tool(
        "lift_ban",
        "Let one banned IP address log in again. Works right away.",
        {"address": {"type": "string", "description": "Exact address from banned_addresses"}},
    ),
    _tool(
        "restart_home_assistant",
        "Check the configuration and restart Home Assistant. Takes a minute or two.",
        {},
    ),
    _tool(
        "create_automation",
        "Create an automation. Home Assistant runs it by itself, without AI. To tell "
        "the user something, use the action ai_mechanic.send_message with data: "
        "{message: ...}. The message can be a template.",
        {
            "summary": {
                "type": "string",
                "description": "When it runs and what it does, in one plain sentence",
            },
            "config": {
                "type": "object",
                "description": "Complete automation: alias, triggers, conditions, "
                "actions, mode",
            },
        },
    ),
    _tool("my_automations", "List the automations made with create_automation.", {}, True),
    _tool(
        "remove_automation",
        "Remove an automation that was made with create_automation.",
        AUTOMATION,
    ),
    _tool(
        "diagnose_bluetooth",
        "Why Bluetooth doesn't work: the adapters, drivers, firmware and log lines of "
        "the machine, and what Home Assistant sees itself. Read-only.",
        {},
        True,
    ),
    _tool(
        "list_containers",
        "List all Docker containers with their state, health, restarts, uptime and "
        "image, and whether Monitor Docker watches them. Read-only.",
        {},
        True,
    ),
    _tool(
        "container_updates",
        "Look up which running containers have a newer image, per Compose project. "
        "Downloads and changes nothing. Takes up to a minute.",
        {},
        True,
    ),
    _tool(
        "control_container",
        "Start, stop or restart one Docker container. Home Assistant can't be stopped.",
        {
            "action": {"type": "string", "enum": list(container_control.ACTIONS)},
            "name": {"type": "string", "description": "Exact name from list_containers"},
        },
    ),
    _tool(
        "update_project",
        "Update all containers of one existing Docker Compose project to the newest "
        "version of their images. Reports by itself when it's done.",
        {"project": {"type": "string", "description": "Exact project from list_containers"}},
    ),
    _tool(
        "compose_settings",
        "See the safe settings of the services in one Compose project: image version, "
        "restart, memory, cpus, timezone and healthcheck. Nothing else is shown.",
        {"project": {"type": "string", "description": "Exact project from list_containers"}},
        True,
    ),
    _tool(
        "change_compose",
        "Change one safe setting of one service in its compose file, and renew that "
        "container. If it fails, the file is put back.",
        {
            "project": {"type": "string", "description": "Exact project from list_containers"},
            "service": {"type": "string", "description": "Exact service from compose_settings"},
            "setting": {"type": "string", "enum": list(container_control.SETTINGS)},
            "old": {"type": "string", "description": "Value now, from compose_settings"},
            "new": {
                "type": "string",
                "description": "New value. version: the image tag only, such as 4.5.10. "
                "restart: no, always, unless-stopped or on-failure. memory: such as "
                "512m or 2g. healthcheck: on or off",
            },
        },
    ),
    _tool(
        "list_yaml",
        "List the user's YAML files (configuration.yaml, scripts, scenes, packages), "
        "or find which lines contain a text.",
        {},
        True,
        {"search": {"type": "string", "description": "Text to look for in all files"}},
    ),
    _tool(
        "read_yaml",
        "Read one YAML file. Passwords are hidden.",
        {"file": {"type": "string", "description": "Path from list_yaml"}},
        True,
        {"start_line": {"type": "integer", "description": "For the rest of a long file"}},
    ),
    _tool(
        "edit_yaml",
        "Change one piece of text in a YAML file. Home Assistant checks the result, "
        "and the file is put back if there is a mistake.",
        {
            "summary": {"type": "string", "description": "What changes, in one plain sentence"},
            "file": {"type": "string", "description": "Path from list_yaml"},
            "old": {
                "type": "string",
                "description": "Exact text to replace, with its indentation. Must "
                "occur once. Keep it small",
            },
            "new": {"type": "string", "description": "The text to put there"},
        },
    ),
    _tool(
        "create_yaml",
        "Add a new package file, as <packages folder>/<topic>/<name>.yaml.",
        {
            "summary": {"type": "string", "description": "What it does, in one plain sentence"},
            "file": {"type": "string"},
            "content": {"type": "string", "description": "Complete content, with a comment on top"},
        },
    ),
    _tool(
        "find_entities",
        "Find entities for a card or automation by name, area or ID. Every word has to match.",
        {"query": {"type": "string", "description": "For example living room temperature"}},
        True,
    ),
    _tool(
        "entity_history",
        "When an entity last changed, and its changes in the last hours or days, "
        "newest first. Also shows the other entities of the same device.",
        {"entity_id": {"type": "string", "description": "From find_entities"}},
        True,
        {"hours": {"type": "integer", "description": "24 if left out, at most 240"}},
    ),
    _tool(
        "find_devices",
        "Devices that Home Assistant has noticed on the network or Bluetooth but that "
        "aren't set up, with an integration that may fit. Marks what wasn't listed "
        "before as new. Only looks.",
        {},
        True,
    ),
    _tool("experiments", "List the cards in the Experiments dashboard.", {}, True),
    _tool(
        "try_card",
        "Put a card in the Experiments dashboard, where the user can look at it. "
        "Doesn't touch any other dashboard.",
        {
            "title": {"type": "string", "description": "Short name of the card"},
            "card": {
                "type": "object",
                "description": "Lovelace card configuration, with a type",
            },
        },
        optional={
            "replace": {
                "type": "integer",
                "description": "Number of the experiment to change instead of adding one",
            }
        },
    ),
    _tool(
        "remove_card",
        "Remove a card from the Experiments dashboard.",
        {"number": {"type": "integer", "description": "Number of the experiment"}},
    ),
    _tool(
        "list_dashboards",
        "The dashboards and views a card can be published to.",
        {},
        True,
    ),
    _tool(
        "read_view",
        "Read the cards of one view of a dashboard, numbered.",
        {
            "dashboard": {"type": "string", "description": "From list_dashboards"},
            "view": {"type": "integer", "description": "From list_dashboards"},
        },
        True,
        {"card": {"type": "integer", "description": "Only this card"}},
    ),
    _tool(
        "publish_card",
        "Copy a card from the Experiments dashboard to one of the user's dashboards, "
        "as a new card or in place of an existing one.",
        {
            "summary": {
                "type": "string",
                "description": "Which card goes to which dashboard and view, in words",
            },
            "number": {"type": "integer", "description": "Number of the experiment"},
            "dashboard": {"type": "string", "description": "From list_dashboards"},
            "view": {"type": "integer", "description": "From list_dashboards"},
        },
        optional={
            "replace": {
                "type": "integer",
                "description": "Number of the existing card to replace, from read_view",
            }
        },
    ),
    _tool(
        "create_dashboard",
        "Make a new dashboard with one empty view, for publish_card. Existing "
        "dashboards aren't changed.",
        {"title": {"type": "string"}},
        optional={"icon": {"type": "string", "description": "For example mdi:broom"}},
    ),
    _tool(
        "request_ability",
        "Write a request for an ability you don't have. The user pastes it to the "
        "Claude that maintains AI Mechanic. Changes nothing in the home.",
        {
            "goal": {"type": "string", "description": "What the user wants to achieve"},
            "stopped_by": {
                "type": "string",
                "description": "What you tried, and the exact message or missing tool "
                "that stopped you",
            },
            "needs": {
                "type": "string",
                "description": "The smallest ability that would solve it: what it "
                "should do, with which input, and what it should return",
            },
        },
        optional={
            "details": {
                "type": "string",
                "description": "Facts that help to build it, such as entity IDs, "
                "integrations or file names. No passwords",
            }
        },
    ),
    _tool(
        "ability_requests",
        "Show the requests for abilities that were made earlier.",
        {},
        True,
    ),
    _tool(
        "update_linux",
        "Update AI Mechanic now, both the half in Home Assistant and the Linux side.",
        {},
    ),
    _tool(
        "fresh_chat",
        "Start a new chat after your answer, to get your newest tools. Your note is kept.",
        {},
    ),
    _tool(
        "save_note",
        "Save a short note for yourself, for after a restart: the topic, the last "
        "action and its result, and open questions. Replaces the note before.",
        {"note": {"type": "string", "description": "At most 1500 characters, no passwords"}},
    ),
    _tool(
        "recall",
        "Your note, your last changes, and the last messages Home Assistant sent the "
        "user. Use it when you don't know what the user is talking about.",
        {},
        True,
    ),
    _tool(
        "read_notifications",
        "Read the notifications in Home Assistant, newest first. With search, only "
        "the lines that contain it.",
        {},
        True,
        {
            "title": {"type": "string", "description": "Only those with this in the title"},
            "search": {"type": "string", "description": "Text to look for in them"},
        },
    ),
    _tool(
        "dismiss_notifications",
        "Dismiss all notifications with a text in their title.",
        {
            "title": {"type": "string", "description": "Text in the title, or the exact id"},
            "count": {
                "type": "integer",
                "description": "How many that are, from read_notifications",
            },
        },
    ),
    _tool("changelog", "What changed in AI Mechanic, and which version each side runs.", {}, True),
    _tool("undo", "Undo the last change to an automation, dashboard, YAML file or compose setting.", {}),
]


TOOL_NAMES = [t["name"] for t in TOOLS]
CHANGING = {t["name"] for t in TOOLS if not t["annotations"]["readOnlyHint"]} - {
    "save_note"
}


def _optional_int(args: dict, key: str) -> int | None:
    return None if args.get(key) is None else int(args[key])


def _json(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def _lines(problems: list[tuple[int, Any]], show_all: bool) -> str:
    shown = problems if show_all else problems[:MAX_LINES]
    text = "\n".join(f"{n}. {p.line}" for n, p in shown)
    if more := len(problems) - len(shown):
        text += f"\n…and {more} less important ones. Mention only how many."
    return text


async def _call(hass: HomeAssistant, mechanic: Mechanic, name: str, args: dict) -> str:
    if name == "scan":
        problems = await mechanic.async_scan_now()
        if not problems:
            return "No problems."
        return _lines(list(enumerate(problems, 1)), args.get("all") is True)
    if name == "last_list":
        await mechanic.async_ensure_scanned()
        return _lines(mechanic.listed(), args.get("all") is True) or "Nothing left."
    if name == "details":
        await mechanic.async_ensure_scanned()
        problem = mechanic.by_number(int(args["number"]))
        return json.dumps(
            {
                "problem": problem.title,
                "kind": problem.kind,
                "fix_with": problem.fix,
                **problem.details,
            },
            default=str,
            ensure_ascii=False,
        )
    if name == "get_automation":
        config = await fixes.get_automation(hass, args["entity_id"])
        return json.dumps(config, default=str, ensure_ascii=False)
    if name == "reload_integration":
        await mechanic.async_ensure_scanned()
        problem = mechanic.by_number(int(args["number"]))
        if problem.fix != "reload_integration":
            raise fixes.FixError("Reloading isn't a fix for this problem.")
        return await fixes.reload_integrations(hass, problem.details["can_reload"])
    if name == "replace_entity":
        undo = await fixes.replace_entity(hass, args["entity_id"], args["old"], args["new"])
        await mechanic.async_changed(undo)
        return "Done. The automation loaded without errors. It can be undone."
    if name == "update_automation":
        undo = await fixes.update_automation(hass, args["entity_id"], dict(args["config"]))
        await mechanic.async_changed(undo)
        return "Done. The automation loaded without errors. It can be undone."
    if name == "install_update":
        return await mechanic.updates.async_begin([str(args["entity_id"])], True)
    if name == "install_updates":
        return await mechanic.updates.async_begin(
            [str(e) for e in args["entity_ids"]], args.get("backup") is not False
        )
    if name == "updates":
        return _json(mechanic.updates.status())
    if name == "stop_updates":
        return mechanic.updates.stop()
    if name == "find_integration":
        return _json(installer.find(hass, str(args["search"])))
    if name == "check_integration":
        return _json(await installer.async_check(hass, mechanic, str(args["repository"])))
    if name == "read_integration_code":
        return installer.read_code(
            mechanic, str(args["repository"]), str(args["file"]), _optional_int(args, "start") or 1
        )
    if name == "install_integration":
        return await installer.async_begin(
            hass,
            mechanic,
            str(args["repository"]),
            args.get("outside_marketplace") is True,
            str(args.get("code_check") or ""),
        )
    if name == "device_controls":
        return json.dumps(
            fixes.device_controls(hass, str(args["name"])), default=str, ensure_ascii=False
        )
    if name == "use_control":
        return await fixes.use_control(hass, str(args["entity_id"]), args.get("option"))
    if name == "switch_device":
        result = await switching.async_switch(
            hass,
            mechanic,
            str(args["entity_id"]),
            str(args["action"]),
            5 if args.get("seconds") is None else int(args["seconds"]),
        )
        return result if isinstance(result, str) else _json(result)
    if name == "voice_devices":
        return _json(voice.list_shared(hass, args.get("search")))
    if name == "share_with_voice":
        result, undo = await voice.async_share(
            hass,
            [str(e) for e in args["entity_ids"]],
            [str(a) for a in args["assistants"]],
            args["share"] is True,
            [str(n) for n in args.get("names") or []],
        )
        await mechanic.async_changed(undo)
        return _json(result)
    if name == "banned_addresses":
        return _json(bans.list_bans(hass))
    if name == "lift_ban":
        return await bans.async_lift(hass, str(args["address"]))
    if name == "restart_home_assistant":
        return await mechanic.async_restart()
    if name == "create_automation":
        entity_id, undo = await fixes.create_automation(hass, dict(args["config"]))
        await mechanic.async_changed(undo)
        return f"Created and running: {entity_id}. It uses no AI. It can be undone."
    if name == "my_automations":
        return _json(fixes.own_automations(hass))
    if name == "remove_automation":
        await fixes.remove_automation(hass, args["entity_id"])
        return "Removed."
    if name == "diagnose_bluetooth":
        return _json(await async_diagnose(hass, mechanic))
    if name == "list_containers":
        overview = await containers.async_overview(hass)
        at, newer = image_updates.newer_ids(mechanic)
        for container in overview["containers"]:
            del container["service"]  # only needed inside AI Mechanic
            if container.pop("id") in newer:
                container["newer_image"] = True
        overview["newer_images_looked_up"] = at or "not yet, use container_updates"
        return _json(overview)
    if name == "container_updates":
        return _json(await image_updates.async_overview(mechanic))
    if name == "control_container":
        return await container_control.async_control(
            hass, str(args["name"]), str(args["action"])
        )
    if name == "update_project":
        return await mechanic.jobs.async_start_update(str(args["project"]))
    if name == "compose_settings":
        return _json(await mechanic.jobs.async_settings(str(args["project"])))
    if name == "change_compose":
        return await mechanic.jobs.async_change(
            *(str(args[k]) for k in ("project", "service", "setting", "old", "new"))
        )
    if name in ("list_yaml", "read_yaml"):
        root = Path(hass.config.config_dir).resolve()
        if name == "list_yaml":
            return _json(
                await hass.async_add_executor_job(
                    yaml_files.list_files, root, args.get("search")
                )
            )
        return await hass.async_add_executor_job(
            yaml_files.read_file,
            root,
            str(args["file"]),
            _optional_int(args, "start_line") or 1,
        )
    if name in ("edit_yaml", "create_yaml"):
        if name == "edit_yaml":
            text, undo = await yaml_files.async_edit(
                hass, str(args["file"]), str(args["old"]), str(args["new"])
            )
        else:
            text, undo = await yaml_files.async_create(
                hass, str(args["file"]), str(args["content"])
            )
        await mechanic.async_changed(undo)
        return f"{text} It can be undone."
    if name == "find_entities":
        return _json(dashboards.find_entities(hass, str(args["query"])))
    if name == "entity_history":
        return _json(
            await async_history(
                hass, str(args["entity_id"]), _optional_int(args, "hours")
            )
        )
    if name == "find_devices":
        found = await async_find_devices(hass, mechanic.stored["told_devices"])
        await mechanic.async_save()
        return _json(found)
    if name == "experiments":
        return _json(await mechanic.experiments.async_list())
    if name == "try_card":
        return await mechanic.experiments.async_try(
            str(args["title"]), args["card"], _optional_int(args, "replace")
        )
    if name == "remove_card":
        return await mechanic.experiments.async_remove(int(args["number"]))
    if name == "list_dashboards":
        return _json(await dashboards.async_list_dashboards(hass))
    if name == "read_view":
        return _json(
            await dashboards.async_read_view(
                hass,
                str(args["dashboard"]),
                int(args["view"]),
                _optional_int(args, "card"),
            )
        )
    if name == "publish_card":
        card = await mechanic.experiments.async_get(int(args["number"]))
        undo = await dashboards.async_publish(
            hass,
            card,
            str(args["dashboard"]),
            int(args["view"]),
            _optional_int(args, "replace"),
        )
        await mechanic.async_changed(undo)
        return "The card is on that dashboard. It can be undone."
    if name == "create_dashboard":
        undo = await dashboards.async_create(hass, str(args["title"]), args.get("icon"))
        await mechanic.async_changed(undo)
        return _json({"dashboard": undo["dashboard"], "view": 1, "note": "It can be undone while empty."})
    if name == "fresh_chat":
        return await mechanic.async_fresh_chat()
    if name == "request_ability":
        if unknown := mechanic.unknown_tools(TOOL_NAMES):
            raise fixes.FixError(
                f"This chat doesn't have its newest tools yet: {', '.join(unknown)}. If one "
                "of those fits, use fresh_chat and ask the user to repeat the question after it. If "
                "none does, use fresh_chat too, and write the request after it."
            )
        request = make_request(
            args, mechanic.claude_version, [tool["name"] for tool in TOOLS]
        )
        await mechanic.async_save_request(request)
        return request["text"]
    if name == "ability_requests":
        return _json(mechanic.requests) if mechanic.requests else "There are none."
    if name == "update_linux":
        return await mechanic.async_update_everything()
    if name == "save_note":
        return await mechanic.async_note(str(args["note"]))
    if name == "recall":
        return mechanic.recall()
    if name == "read_notifications":
        return _json(notifications.read(hass, args.get("title"), args.get("search")))
    if name == "dismiss_notifications":
        return notifications.dismiss(hass, str(args["title"]), int(args["count"]))
    if name == "changelog":
        return _json(
            {
                "home_assistant_side": VERSION,
                "claude_side": mechanic.claude_status,
                "changes": CHANGES,
            }
        )
    if name == "ignore":
        return await mechanic.async_ignore(
            str(args["what"]), str(args["text"]), args.get("while_entity"), args.get("while_state")
        )
    if name == "ignored":
        return "\n".join(
            f"{n}. {describe_rule(hass, r)}"
            for n, r in enumerate(mechanic.ignored, 1)
        ) or "Nothing is ignored."
    if name == "unignore":
        return await mechanic.async_unignore(int(args["number"]))
    if name == "undo":
        return await mechanic.async_undo()
    raise fixes.FixError("Unknown tool.")


def _key_is_right(mechanic: Mechanic, request: web.Request) -> bool:
    given = request.headers.get("Authorization", "").removeprefix("Bearer ")
    return hmac.compare_digest(
        given.encode(), mechanic.entry.data[CONF_KEY].encode()
    )


async def async_handle(
    hass: HomeAssistant, mechanic: Mechanic, kind: str, request: web.Request
) -> web.Response:
    """Answer a request that came in through views.py."""
    if not _key_is_right(mechanic, request):
        return web.Response(status=HTTPStatus.UNAUTHORIZED)
    if kind == "heartbeat":
        try:
            body = await request.json()
        except ValueError:
            body = None  # versions before 0.9.0 send nothing
        if not isinstance(body, dict):
            body = {}
        if body.get("worker") is True:  # looks for jobs, says nothing about Claude
            return web.json_response(await mechanic.jobs.async_worker(body))
        if body.get("recall") is True:  # Claude is starting
            return web.Response(text=await mechanic.async_chat_started())
        update_now = await mechanic.async_heartbeat(body)
        return web.json_response(
            {
                "ok": True,
                "version": VERSION,
                "update_now": update_now,
                "new_tools": bool(mechanic.unknown_tools(TOOL_NAMES)),
            }
        )

    try:
        message = await request.json()
    except ValueError:
        message = None
    if not isinstance(message, dict):
        return web.Response(status=HTTPStatus.BAD_REQUEST)
    if "id" not in message:
        return web.Response(status=HTTPStatus.ACCEPTED)
    method, params = message.get("method"), message.get("params") or {}
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    if method == "initialize":
        wanted = params.get("protocolVersion")
        reply["result"] = {
            "protocolVersion": wanted if wanted in PROTOCOLS else PROTOCOLS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "ai-mechanic", "version": VERSION},
        }
    elif method == "ping":
        reply["result"] = {}
    elif method == "tools/list":
        reply["result"] = {"tools": TOOLS}
        await mechanic.async_listed_tools(TOOL_NAMES)
    elif method == "tools/call":
        reply["result"] = await _tool_result(hass, mechanic, params)
    else:
        reply["error"] = {"code": -32601, "message": "Method not found"}
    return web.json_response(reply)


async def _tool_result(
    hass: HomeAssistant, mechanic: Mechanic, params: dict
) -> dict[str, Any]:
    name = params.get("name", "")
    failed = False
    try:
        text = await _call(hass, mechanic, name, params.get("arguments") or {})
    except (HomeAssistantError, vol.Invalid) as err:
        text, failed = str(err), True
    except (KeyError, TypeError, ValueError) as err:
        text, failed = f"Wrong or missing input: {err}", True
    except Exception:
        _LOGGER.exception("Tool %s failed", name)
        text, failed = "Something went wrong. See the Home Assistant log.", True
    if name in CHANGING:
        await mechanic.async_remember(
            "action",
            describe_action(name, params.get("arguments") or {}, text, failed),
        )
    return {"content": [{"type": "text", "text": text}], "isError": failed}
