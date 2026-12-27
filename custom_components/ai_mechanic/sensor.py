"""Number of problems."""

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .mechanic import Mechanic


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add: AddConfigEntryEntitiesCallback
) -> None:
    """Add the sensor."""
    async_add([ProblemSensor(hass.data[DOMAIN])])


class ProblemSensor(SensorEntity):
    """Counts the problems found in the last scan."""

    _attr_should_poll = False
    _attr_has_entity_name = False
    _attr_name = "AI Mechanic problems"
    _attr_icon = "mdi:wrench"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, mechanic: Mechanic) -> None:
        """Initialize."""
        self._mechanic = mechanic
        self._attr_unique_id = f"{DOMAIN}_problems"

    async def async_added_to_hass(self) -> None:
        """Follow the scans."""
        self._mechanic.listeners.append(self.async_write_ha_state)
        self.async_on_remove(
            lambda: self._mechanic.listeners.remove(self.async_write_ha_state)
        )

    @property
    def native_value(self) -> int | None:
        """Return the count."""
        return len(self._mechanic.problems) if self._mechanic.last_scan else None
