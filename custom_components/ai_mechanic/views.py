"""The fixed part: addresses that Home Assistant can't replace while running.

These only pass requests on to the current code. After changing this file,
or async_setup in __init__.py, raise SHELL_VERSION in const.py. The update
then asks for a restart.
"""

from http import HTTPStatus

from aiohttp import web

from homeassistant.components.http import HomeAssistantView

from .const import DOMAIN


class _View(HomeAssistantView):
    requires_auth = False  # mcp.py checks AI Mechanic's own key
    kind = ""

    async def post(self, request: web.Request) -> web.Response:
        """Pass a request on."""
        mechanic = request.app["hass"].data.get(DOMAIN)
        if mechanic is None:  # not set up, or updating right now
            return web.Response(status=HTTPStatus.SERVICE_UNAVAILABLE)
        response: web.Response = await mechanic.handle(self.kind, request)
        return response


class HeartbeatView(_View):
    """Lets Claude's machine say it's alive."""

    url = "/api/ai_mechanic/heartbeat"
    name = "api:ai_mechanic:heartbeat"
    kind = "heartbeat"


class McpView(_View):
    """Claude's tools."""

    url = "/api/ai_mechanic/mcp"
    name = "api:ai_mechanic:mcp"
    kind = "mcp"
