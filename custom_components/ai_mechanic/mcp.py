"""The small set of tools Claude gets, served over MCP.

This uses its own key, so Claude never holds a Home Assistant login.
"""

from __future__ import annotations

import hmac
from http import HTTPStatus
import json
import logging
from typing import Any

from aiohttp import web
import voluptuous as vol

from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from . import fixes
from .const import CONF_KEY, DOMAIN, MAX_LINES
from .mechanic import Mechanic
from .scanner import IGNORABLE

_LOGGER = logging.getLogger(__name__)
PROTOCOLS = ("2025-06-18", "2025-03-26", "2025-11-25")

NUMBER = {"number": {"type": "integer", "description": "Number from the last list"}}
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
        "install_update",
        "Make a backup and install one update.",
        {"entity_id": {"type": "string", "description": "For example update.home_assistant_core_update"}},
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
        "restart_home_assistant",
        "Check the configuration and restart Home Assistant. Takes a minute or two.",
        {},
    ),
    _tool("undo", "Undo the last automation change.", {}),
]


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
        return await mechanic.async_begin_update(args["entity_id"])
    if name == "device_controls":
        return json.dumps(
            fixes.device_controls(hass, str(args["name"])), default=str, ensure_ascii=False
        )
    if name == "use_control":
        return await fixes.use_control(hass, str(args["entity_id"]), args.get("option"))
    if name == "restart_home_assistant":
        return await mechanic.async_restart()
    if name == "ignore":
        return await mechanic.async_ignore(str(args["what"]), str(args["text"]))
    if name == "ignored":
        return "\n".join(
            f"{n}. {r['what']}: name contains '{r['text']}'"
            for n, r in enumerate(mechanic.ignored, 1)
        ) or "Nothing is ignored."
    if name == "unignore":
        return await mechanic.async_unignore(int(args["number"]))
    if name == "undo":
        return await mechanic.async_undo()
    raise fixes.FixError("Unknown tool.")


class _View(HomeAssistantView):
    requires_auth = False  # checked below, with AI Mechanic's own key

    def _mechanic(self, request: web.Request) -> Mechanic | None:
        mechanic: Mechanic | None = request.app["hass"].data.get(DOMAIN)
        given = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if mechanic and hmac.compare_digest(
            given.encode(), mechanic.entry.data[CONF_KEY].encode()
        ):
            return mechanic
        return None


class HeartbeatView(_View):
    """Lets Claude's machine say it's alive."""

    url = "/api/ai_mechanic/heartbeat"
    name = "api:ai_mechanic:heartbeat"

    async def post(self, request: web.Request) -> web.Response:
        """Handle a heartbeat."""
        if not (mechanic := self._mechanic(request)):
            return web.Response(status=HTTPStatus.UNAUTHORIZED)
        await mechanic.async_heartbeat()
        return web.json_response({"ok": True})


class McpView(_View):
    """Minimal stateless MCP server."""

    url = "/api/ai_mechanic/mcp"
    name = "api:ai_mechanic:mcp"

    async def post(self, request: web.Request) -> web.Response:
        """Handle one JSON-RPC message."""
        if not (mechanic := self._mechanic(request)):
            return web.Response(status=HTTPStatus.UNAUTHORIZED)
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
                "serverInfo": {"name": "ai-mechanic", "version": "0.4.0"},
            }
        elif method == "ping":
            reply["result"] = {}
        elif method == "tools/list":
            reply["result"] = {"tools": TOOLS}
        elif method == "tools/call":
            reply["result"] = await self._tool_result(request, mechanic, params)
        else:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        return web.json_response(reply)

    async def _tool_result(
        self, request: web.Request, mechanic: Mechanic, params: dict
    ) -> dict[str, Any]:
        name = params.get("name", "")
        failed = False
        try:
            text = await _call(
                request.app["hass"], mechanic, name, params.get("arguments") or {}
            )
        except (HomeAssistantError, vol.Invalid) as err:
            text, failed = str(err), True
        except (KeyError, TypeError, ValueError) as err:
            text, failed = f"Wrong or missing input: {err}", True
        except Exception:
            _LOGGER.exception("Tool %s failed", name)
            text, failed = "Something went wrong. See the Home Assistant log.", True
        return {"content": [{"type": "text", "text": text}], "isError": failed}
