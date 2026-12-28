"""Tests for sharing devices with Alexa and Google."""

import json
from types import SimpleNamespace as NS

import pytest

from homeassistant.components.homeassistant.exposed_entities import async_expose_entity, async_should_expose
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .test_mechanic import mechanic, tool  # noqa: F401

FAN = "fan.living_room_ac0650_cloud_air_purifier"


@pytest.fixture
async def cloud(hass):
    """Home Assistant Cloud, with the real settings behind it."""
    assert await async_setup_component(hass, "homeassistant", {})

    class Config:
        agent_user_id = "SECRET-USER"

        def __init__(self, key, good):
            self.key, self.good, self.answer, self.syncs, self.filter = key, good, good, 0, None

        def should_expose(self, entity_id):
            return async_should_expose(hass, self.key, entity_id) if self.filter is None else self.filter

        async def async_sync_entities(self, user=None):
            self.syncs += 1
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    alexa, google = Config("cloud.alexa", True), Config("cloud.google_assistant", 200)

    async def get_alexa():
        return alexa

    async def get_google():
        return google

    prefs = NS(alexa_enabled=True, google_enabled=True)
    found = NS(is_logged_in=True, subscription_expired=False, alexa=alexa, google=google, prefs=prefs,
               client=NS(prefs=prefs, get_alexa_config=get_alexa, get_google_config=get_google))
    hass.data["cloud"] = found
    er.async_get(hass).async_get_or_create(
        "fan", "philips", "1", suggested_object_id=FAN.split(".")[1], original_name="AC0650 (cloud) Air Purifier")
    hass.states.async_set(FAN, "on", {"friendly_name": "Living room AC0650 (cloud) Air Purifier"})
    return found


async def _share(client, entity=FAN, share=True, assistants=("alexa", "google"), **more):
    ids = [entity] if isinstance(entity, str) else entity
    text, failed = await tool(
        client, "share_with_voice", summary="x", entity_ids=ids, assistants=list(assistants), share=share, **more)
    return text if failed else json.loads(text)


async def _list(client, **args):
    return json.loads((await tool(client, "voice_devices", **args))[0])


async def test_share_with_a_name_and_undo(hass, mechanic, cloud, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    assert (await _list(client))["shared"] == []
    result = await _share(client, names=["Air purifier"])
    assert result["now"][0]["assistants"] == ["alexa", "google"]
    assert result["now"][0]["names"][0] == "Air purifier" and len(result["now"][0]["names"]) == 2
    assert result["sync"] == {"alexa": "done", "google": "done"} and cloud.alexa.syncs == cloud.google.syncs == 1
    listed = await _list(client, search="purifier")
    assert listed["total"] == 1 and listed["status"] == {"alexa": "on", "google": "on"}
    assert (await _list(client, search="nothing"))["total"] == 0
    # The same name again doesn't pile up
    assert len((await _share(client, names=["air purifier"]))["now"][0]["names"]) == 2
    result = await _share(client, share=False, assistants=["google"])
    assert result["now"][0]["assistants"] == ["alexa"]
    assert not (await tool(client, "undo"))[1]
    assert (await _list(client))["shared"][0]["assistants"] == ["alexa", "google"]
    assert "SECRET" not in json.dumps([listed, result])


async def test_undo_brings_back_the_old_name(hass, mechanic, cloud, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    registry = er.async_get(hass)
    before = list(registry.async_get(FAN).aliases)
    await _share(client, names=["Air purifier"])
    await mechanic.async_save()
    assert not (await tool(client, "undo"))[1]
    assert list(registry.async_get(FAN).aliases) == before
    assert (await _list(client))["shared"] == []


async def test_sync_problems(hass, mechanic, cloud, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    cloud.alexa.answer, cloud.google.answer = RuntimeError("SECRET"), 500
    result = await _share(client)
    assert "discover devices" in result["sync"]["alexa"] and "sync my devices" in result["sync"]["google"]
    assert "SECRET" not in json.dumps(result)
    cloud.google.filter = False
    assert "YAML" in (await _share(client))["sync"]["google"]
    hass.states.async_set("light.a", "on", {"friendly_name": "Lamp"})
    hass.states.async_set("light.b", "on", {"friendly_name": "lamp"})
    await _share(client, "light.a")
    assert (await _share(client, "light.b"))["same_name_as"] == ["light.a"]


async def test_not_set_up(hass, mechanic, cloud, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    cloud.prefs.google_enabled = False
    assert "google: off" in await _share(client)
    assert isinstance(await _share(client, assistants=["alexa"]), dict)
    cloud.subscription_expired = True
    assert "has ended" in await _share(client)
    del hass.data["cloud"]
    assert "isn't signed in" in await _share(client)
    assert "isn't signed in" in (await _list(client))["status"]["alexa"]


async def test_refused(hass, mechanic, cloud, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    entry = MockConfigEntry()
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("x", "1")})
    registry = er.async_get(hass)
    registry.async_get_or_create("lock", "x", "1", device_id=device.id)
    beside = registry.async_get_or_create("switch", "x", "2", device_id=device.id).entity_id
    for entity_id, more in {
        "lock.front": {}, "alarm_control_panel.home": {}, beside: {}, "cover.x": {"device_class": "garage"},
        "cover.driveway_gate": {}, "switch.garage": {}, "switch.x": {"friendly_name": "Voordeur"}, "script.hello": {},
        "camera.a": {}, "person.me": {}, "automation.x": {}, "switch.group": {"entity_id": ["lock.front"]},
    }.items():
        hass.states.async_set(entity_id, "on", more)
        assert isinstance(await _share(client, entity_id), str), entity_id
        assert isinstance(await _share(client, [FAN, entity_id]), str), entity_id
    for more in ({"entity": "fan.nope"}, {"entity": []}, {"assistants": []}, {"assistants": ["siri"]},
                 {"names": ["x" * 60]}, {"names": ["a<b>"]}, {"names": ["Front lock"]}, {"names": ["x"], "share": False},
                 {"entity": [f"light.x{n}" for n in range(30)]}):
        assert isinstance(await _share(client, **more), str), more
    assert not cloud.alexa.syncs and (await _list(client))["shared"] == []
    # What opens the home can be taken away, and a shared lock is only counted
    async_expose_entity(hass, "cloud.alexa", "cover.driveway_gate", True)
    async_expose_entity(hass, "cloud.alexa", "lock.front", True)
    listed = await _list(client)
    assert listed["locks_or_alarms_not_shown"] == 1 and listed["total"] == 1
    assert (await _share(client, "cover.driveway_gate", share=False))["now"][0]["assistants"] == []
    # These are fine
    for entity_id in ("light.garage", "cover.bedroom_curtain", "binary_sensor.front_door", "fan.garage"):
        hass.states.async_set(entity_id, "on")
        assert isinstance(await _share(client, entity_id), dict), entity_id
