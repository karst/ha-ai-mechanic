"""Setup screens."""

from __future__ import annotations

import secrets
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)

from .const import (
    CONF_AUTO_FIX,
    CONF_AUTO_UPDATE,
    CONF_BATTERY,
    CONF_BOT_TOKEN,
    CONF_CHAT_ID,
    CONF_DAILY,
    CONF_KEY,
    CONF_SCAN_TIME,
    DEFAULT_BATTERY,
    DEFAULT_SCAN_TIME,
    DOMAIN,
)
from .mechanic import async_send_telegram


class MechanicConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up AI Mechanic."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize."""
        self._data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask for the Telegram bot."""
        errors = {}
        if user_input is not None:
            token = user_input[CONF_BOT_TOKEN].strip()
            chat = user_input[CONF_CHAT_ID].strip()
            if await async_send_telegram(
                self.hass, token, chat, "👋 AI Mechanic can reach you here."
            ):
                self._data = {
                    CONF_BOT_TOKEN: token,
                    CONF_CHAT_ID: chat,
                    CONF_KEY: secrets.token_urlsafe(32),
                }
                return await self.async_step_key()
            errors["base"] = "telegram"
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                vol.Schema(
                    {
                        vol.Required(CONF_BOT_TOKEN): TextSelector(
                            TextSelectorConfig(type=TextSelectorType.PASSWORD)
                        ),
                        vol.Required(CONF_CHAT_ID): TextSelector(),
                    }
                ),
                user_input,
            ),
            errors=errors,
        )

    async def async_step_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the key for Claude's machine."""
        if user_input is not None:
            return self.async_create_entry(title="AI Mechanic", data=self._data)
        return self.async_show_form(
            step_id="key", description_placeholders={"key": self._data[CONF_KEY]}
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the settings screen."""
        return MechanicOptionsFlow()


class MechanicOptionsFlow(OptionsFlow):
    """Change settings."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Show the settings."""
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options
        return self.async_show_form(
            step_id="init",
            description_placeholders={"key": self.config_entry.data[CONF_KEY]},
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_DAILY, default=current.get(CONF_DAILY, True)
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_SCAN_TIME,
                        default=current.get(CONF_SCAN_TIME, DEFAULT_SCAN_TIME),
                    ): TimeSelector(),
                    vol.Required(
                        CONF_BATTERY, default=current.get(CONF_BATTERY, DEFAULT_BATTERY)
                    ): NumberSelector(
                        NumberSelectorConfig(min=1, max=50, unit_of_measurement="%")
                    ),
                    vol.Required(
                        CONF_AUTO_FIX, default=current.get(CONF_AUTO_FIX, True)
                    ): BooleanSelector(),
                    vol.Required(
                        CONF_AUTO_UPDATE, default=current.get(CONF_AUTO_UPDATE, True)
                    ): BooleanSelector(),
                }
            ),
        )
