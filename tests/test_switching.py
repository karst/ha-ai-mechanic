"""Tests for switching a device to test something."""

import asyncio
import json
from unittest.mock import patch

import pytest

from custom_components.ai_mechanic import switching
from custom_components.ai_mechanic.const import DOMAIN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .test_mechanic import mechanic, sent, tool  # noqa: F401

PLUG = "switch.ice_maker_outlet"


@pytest.fixture
def plug(hass, monkeypatch):
    """A plug that does what it's told, unless `broken` says otherwise."""
    for name, value in {"CONFIRM": 0.05, "SETTLE": 0, "RETRY": (0, 0, 0)}.items():
        monkeypatch.setattr(switching, name, value)
    real = asyncio.sleep
    waited = []

    async def sleep(seconds, *_):
        waited.append(seconds)
        await real(0.01)

    monkeypatch.setattr(switching.asyncio, "sleep", sleep)
    log, broken = [], []

    async def turn(call):
        log.append(call.service)
        if broken:
            if (problem := broken.pop(0)) == "raise":
                raise HomeAssistantError("nope")
            if problem:
                return
        state = call.service.removeprefix("turn_")
        hass.states.async_set(call.data["entity_id"], state, {"friendly_name": "Ice Maker"})
        if state == "on":
            hass.states.async_set("automation.sync", "on", {"friendly_name": "Sync", "last_triggered": dt_util.utcnow()})

    for domain in ("switch", "light", "input_boolean"):
        for service in ("turn_on", "turn_off"):
            hass.services.async_register(domain, service, turn)
    hass.states.async_set(PLUG, "on", {"friendly_name": "Ice Maker"})
    hass.states.async_set("automation.old", "on", {"last_triggered": dt_util.utc_from_timestamp(5)})
    return type("Plug", (), {"log": log, "broken": broken, "waited": waited})


async def _do(client, action, entity_id=PLUG, **more):
    text, failed = await tool(client, "switch_device", summary="x", entity_id=entity_id, action=action, **more)
    return text if failed or not text.startswith("{") else json.loads(text)


async def test_off_and_on_again(hass, mechanic, plug, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    result = await _do(client, "off_on", seconds=7)
    assert plug.log == ["turn_off", "turn_on"] and 7 in plug.waited
    assert result["went_off"] and result["came_back_on"] and result["now"] == "on"
    assert result["automations_that_ran"] == ["Sync"]
    assert mechanic.stored["switch_back"] is None and not mechanic.switching
    assert (await _do(client, "off"))["now"] == "off"
    assert "already off" in await _do(client, "off_on")
    assert (await _do(client, "on"))["worked"] is True


async def test_always_back_on(hass, mechanic, plug, aioclient_mock, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    plug.broken[:] = ["raise", "raise", True]  # off fails, and so do two attempts to switch on
    hass.states.async_set(PLUG, "on")
    result = await _do(client, "off_on")
    assert result["went_off"] is False and result["now"] == "on"
    plug.broken[:] = [False, True, "raise", True]
    result = await _do(client, "off_on")
    assert result["came_back_on"] is False and result["now"] == "off"
    assert "didn't come back on" in sent(aioclient_mock)[-1]
    assert mechanic.stored["switch_back"] is None


async def test_restart_in_the_middle(hass, mechanic, plug, aioclient_mock):  # noqa: F811
    hass.states.async_set(PLUG, "off", {"friendly_name": "Ice Maker"})
    await mechanic.async_switch_back(PLUG)
    await hass.config_entries.async_reload(mechanic.entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(PLUG).state == "on" and plug.log == ["turn_on"]
    assert sent(aioclient_mock) == ["✅ A test was interrupted. Ice Maker is on again."]
    assert hass.data[DOMAIN].stored["switch_back"] is None


async def test_a_long_test_reports_later(hass, mechanic, plug, aioclient_mock, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    assert "Started" in await _do(client, "off_on", seconds=300)
    assert "still running" in await _do(client, "off")
    with pytest.raises(HomeAssistantError, match="test is still running"):
        await mechanic.async_restart()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "was off for 300 seconds and is on again. Automations that ran: Sync" in sent(aioclient_mock)[-1]


async def test_refused(hass, mechanic, plug, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    entry = MockConfigEntry()
    entry.add_to_hass(hass)
    from homeassistant.helpers import device_registry as dr

    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("x", "1")})
    registry = er.async_get(hass)
    registry.async_get_or_create("lock", "x", "1", device_id=device.id)
    beside = registry.async_get_or_create("switch", "x", "2", device_id=device.id).entity_id
    setting = registry.async_get_or_create("switch", "x", "3", entity_category=er.EntityCategory.CONFIG).entity_id
    for entity_id, name in {
        beside: "Beep", setting: "Child", "switch.garage_door": "x", "switch.a": "Front gate", "switch.b": "Voordeur",
        "switch.c": "Siren", "input_boolean.lock": "Lock", "switch.router": "x", "switch.d": "Mini PC",
        "switch.hknightplaza_plug": "x", "lock.front": "x", "cover.garage": "x", "media_player.tv": "TV",
    }.items():
        hass.states.async_set(entity_id, "on", {"friendly_name": name})
        assert isinstance(await _do(client, "off_on", entity_id), str), entity_id
    hass.states.async_set("switch.group", "on", {"entity_id": ["switch.garage_door"]})
    hass.states.async_set("switch.gone", "unavailable")
    for entity_id in ("switch.group", "switch.gone", "switch.nothing", "all"):
        assert isinstance(await _do(client, "off", entity_id), str), entity_id
    for more in ({"seconds": 0}, {"seconds": 9999}):
        assert isinstance(await _do(client, "off_on", **more), str)
    assert isinstance(await _do(client, "toggle"), str) and not plug.log
    # Allowed: these only look like it
    for entity_id, name in {"light.front_door": "Front door", "switch.outdoor_socket": "Outdoor", "input_boolean.x": "Guests"}.items():
        hass.states.async_set(entity_id, "on", {"friendly_name": name})
        assert (await _do(client, "off", entity_id))["worked"]


async def test_updates_wait_for_a_test(hass, mechanic):  # noqa: F811
    hass.states.async_set("update.mech", "on", {"release_url": "https://github.com/karst/ha-ai-mechanic"})
    mechanic.switching = True
    with patch.object(hass, "services"):
        assert await mechanic._update_self(None) == "unavailable"
