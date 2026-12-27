"""AI Mechanic: finds problems, reports them briefly, and lets Claude help fix them."""

from __future__ import annotations

from functools import partial

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .mcp import async_handle
from .mechanic import Mechanic
from .views import HeartbeatView, McpView

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
MESSAGE_SCHEMA = vol.Schema({vol.Required("message"): cv.string})
PLATFORMS = [Platform.BUTTON, Platform.SENSOR]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the endpoints once. They refuse everything until set up."""
    hass.http.register_view(McpView())
    hass.http.register_view(HeartbeatView())
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Start AI Mechanic."""
    mechanic = Mechanic(hass, entry)
    mechanic.handle = partial(async_handle, hass, mechanic)
    await mechanic.async_start()
    hass.data[DOMAIN] = mechanic

    async def _send_message(call: ServiceCall) -> None:
        await mechanic.async_automation_message(call.data["message"])

    # Registered here and not in async_setup, so updates can replace it.
    hass.services.async_register(DOMAIN, "send_message", _send_message, MESSAGE_SCHEMA)
    entry.async_on_unload(
        lambda: hass.services.async_remove(DOMAIN, "send_message")
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def _reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Stop AI Mechanic."""
    if unloaded := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        hass.data.pop(DOMAIN)
    return unloaded
