"""Tests for the history of an entity, with a real recorder."""

from datetime import timedelta

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.ai_mechanic.entity_history import async_history
from custom_components.ai_mechanic.fixes import FixError
from homeassistant.helpers import device_registry as dr, entity_registry as er


@pytest.fixture(autouse=True)
def _custom():
    """Replace the one in conftest, because the recorder has to start first."""


async def test_changes_newest_first(recorder_mock, hass, freezer):
    start = freezer.time_to_freeze
    entry = MockConfigEntry(domain="x")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("x", "1")})
    registry = er.async_get(hass)
    bed = registry.async_get_or_create("binary_sensor", "x", "bed", device_id=device.id, config_entry=entry).entity_id
    battery = registry.async_get_or_create("sensor", "x", "battery", device_id=device.id, config_entry=entry).entity_id
    registry.async_get_or_create("lock", "x", "l", device_id=device.id, config_entry=entry)
    hass.states.async_set("lock.x_l", "locked")
    for minute, state in enumerate(["off", "on", "off", "unavailable", "off"]):
        freezer.move_to(start + timedelta(hours=1, minutes=minute))
        hass.states.async_set(bed, state)
        hass.states.async_set(battery, str(90 - minute))
    await async_wait_recording_done(hass)
    freezer.move_to(start + timedelta(hours=3))
    found = await async_history(hass, bed, None)
    assert found["recorded"] and found["number_of_changes"] == 5 and found["period_hours"] == 24
    assert [c["state"] for c in found["changes"]] == ["off", "unavailable", "off", "on", "off"]
    assert found["count_per_state"] == {"off": 3, "unavailable": 1, "on": 1}
    assert "last_changed_note" not in found
    assert [(s["entity_id"], s["state"]) for s in found["same_device"]] == [(battery, "86")]
    # Nothing in the period: last_changed still says when
    found = await async_history(hass, bed, 1)
    assert found["changes"] == [] and found["last_changed"]
    assert (await async_history(hass, bed, 9999))["period_hours"] == 240


async def test_busy_sensor_is_capped(recorder_mock, hass):
    for n in range(100):
        hass.states.async_set("sensor.power", str(n))
    await async_wait_recording_done(hass)
    found = await async_history(hass, "sensor.power", 1)
    assert found["number_of_changes"] == 100 and len(found["changes"]) == 60 and "note" in found
    assert found["changes"][0]["state"] == "99" and "count_per_state" not in found
    assert "last_changed_note" in found  # Home Assistant has only just started


@pytest.fixture
def recorder_config(request):
    """Record everything, or only sensors in the test that is about that."""
    if "not_recorded" in request.node.name:
        return {"include": {"domains": ["sensor"]}}
    return None


async def test_says_when_it_is_not_recorded(recorder_mock, hass):
    hass.states.async_set("binary_sensor.bed", "off")
    found = await async_history(hass, "binary_sensor.bed", 24)
    assert found["recorded"] is False and "changes" not in found
    assert "not mean that nothing happened" in found["recorded_note"]
    hass.states.async_set("sensor.battery", "80")
    assert (await async_history(hass, "sensor.battery", 24))["recorded"] is True


async def test_limits(recorder_mock, hass):
    for entity_id in ("lock.front", "alarm_control_panel.home", "person.me", "device_tracker.phone"):
        hass.states.async_set(entity_id, "x")
        with pytest.raises(FixError, match="off limits"):
            await async_history(hass, entity_id, 24)
    with pytest.raises(FixError, match="no such entity"):
        await async_history(hass, "sensor.nope", 24)


async def test_works_without_recorder(hass):
    hass.states.async_set("sensor.a", "1")
    assert (await async_history(hass, "sensor.a", 24))["recorded"] is False
