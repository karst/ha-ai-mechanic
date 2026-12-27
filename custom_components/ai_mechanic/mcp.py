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
from .const import CONF_KEY, DOMAIN
from .mechanic import Mechanic

_LOGGER = logging.getLogger(__name__)
PROTOCOLS = ("2025-06-18", "2025-03-26", "2025-11-25")

NUMBER = {"number": {"type": "integer", "description": "Number from the last list"}}
AUTOMATION = {
    "entity_id": {"type": "string", "description": "For example automation.hall_lights"}
}


def _tool(name: str, description: str, properties: dict, read_only: bool = False) -> dict:
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(properties),
        },
        "annotations": {"readOnlyHint": read_only},
    }


TOOLS = [
    _tool("scan", "Scan now and list every current problem with new numbers.", {}, True),
    _tool(
        "last_list",
        "The problems from the last message the user got, with the same numbers. "
        "Use this when the user mentions a number.",
        {},
        True,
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
    _tool("undo", "Undo the last automation change.", {}),
]


async def _call(hass: HomeAssistant, mechanic: Mechanic, name: str, args: dict) -> str:
    if name == "scan":
        problems = await mechanic.async_scan_now()
        if not problems:
            return "No problems."
        return "\n".join(f"{n}. {p.line}" for n, p in enumerate(problems, 1))
    if name == "last_list":
        await mechanic.async_ensure_scanned()
        return "\n".join(f"{n}. {p.line}" for n, p in mechanic.listed()) or "Nothing left."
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
        return await fixes.reload_integration(hass, problem.details["entry_id"])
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
                "serverInfo": {"name": "ai-mechanic", "version": "0.1.0"},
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
