"""Scan now button."""

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .mechanic import Mechanic, format_list


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add: AddConfigEntryEntitiesCallback
) -> None:
    """Add the button."""
    async_add([ScanButton(hass.data[DOMAIN])])


class ScanButton(ButtonEntity):
    """Scans and always sends the result."""

    _attr_has_entity_name = False
    _attr_name = "AI Mechanic scan now"
    _attr_icon = "mdi:wrench-clock"

    def __init__(self, mechanic: Mechanic) -> None:
        """Initialize."""
        self._mechanic = mechanic
        self._attr_unique_id = f"{DOMAIN}_scan"

    async def async_press(self) -> None:
        """Scan now."""
        problems = await self._mechanic.async_scan_now()
        await self._mechanic.async_tell(
            format_list(problems, "Found now:") if problems else "✅ No problems found."
        )
