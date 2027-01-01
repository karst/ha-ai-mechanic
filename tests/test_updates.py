"""Tests for installing many updates."""

import asyncio
from datetime import timedelta
import json
from types import SimpleNamespace as NS

import pytest

from custom_components.ai_mechanic import updates
from custom_components.ai_mechanic.const import DOMAIN
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .test_mechanic import mechanic, sent, tool  # noqa: F401


@pytest.fixture
def house(hass, monkeypatch):
    """Four updates, and a backup, that do what `how` says."""
    monkeypatch.setattr(updates, "CONFIRM", 1)
    log, how, gates = [], {}, []

    async def act(key):
        log.append(key)
        what = how.get(key)
        if what == "hang":
            gates.append(asyncio.Event())
            await gates[-1].wait()
        elif what:
            raise HomeAssistantError(what)

    async def install(call):
        entity_id = call.data["entity_id"]
        await act(entity_id)
        if how.get(f"{entity_id} stays") is None:
            hass.states.async_set(entity_id, "off", hass.states.get(entity_id).attributes)

    async def backup(_call):
        await act("backup")

    hass.services.async_register("update", "install", install)
    hass.services.async_register("backup", "create_automatic", backup)
    for name in "abcd":
        hass.states.async_set(f"update.{name}", "on", {
            "title": name.upper(), "installed_version": "1", "latest_version": "2", "supported_features": 1})
    return NS(log=log, how=how, gates=gates, ids=[f"update.{n}" for n in "abcd"])


async def _start(client, ids, **more):
    return await tool(client, "install_updates", summary="x", entity_ids=ids, **more)


async def _spin(check):
    for _ in range(300):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


async def _done(mechanic):  # noqa: F811
    await _spin(lambda: mechanic.stored["updating"] is None)
    await asyncio.sleep(0.02)


async def test_all_with_one_backup_and_one_message(hass, mechanic, house, aioclient_mock, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    house.how["update.b"] = "no space left\nmore"
    ir.async_create_issue(hass, "marketplace", "restart_required_x", is_fixable=True,
                          severity=ir.IssueSeverity.WARNING, translation_key="restart_required")
    text, failed = await _start(client, [*house.ids, "update.a", "update.nope"])
    assert not failed and "4 updates" in text and "update.nope: there is no such update" in text
    await _done(mechanic)
    assert house.log == ["backup", *house.ids]
    assert sent(aioclient_mock) == [
        "✅ 3 of 4 updates are installed.\n❌ B failed: no space left\n"
        'Home Assistant needs a restart to use them. Say "restart".']


async def test_one_that_hangs_does_not_block(hass, mechanic, house, aioclient_mock, hass_client_no_auth, monkeypatch):  # noqa: F811
    client = await hass_client_no_auth()
    monkeypatch.setattr(updates, "INSTALL_WITHIN", 0.3)
    house.how.update({"update.a": "hang", "update.c stays": True})
    assert not (await _start(client, house.ids, backup=False))[1]
    await _spin(lambda: house.log == ["update.a"])
    status = json.loads((await tool(client, "updates"))[0])
    assert status["busy_with"].startswith("update 1 of 4, A, for 0 minutes")
    assert [i["state"] for i in status["this_run"]] == ["running", "waiting", "waiting", "waiting"]
    for name, args in (("install_update", {"entity_id": "update.d"}), ("restart_home_assistant", {}), ("update_linux", {})):
        text, failed = await tool(client, name, **args)
        assert failed and "update 1 of 4, A" in text
    await _done(mechanic)
    text = sent(aioclient_mock)[-1]
    assert "2 of 4" in text and "⏳ A: not finished" in text and "⚠️ C gave no error" in text
    assert "backup" not in house.log
    # It wasn't cut off: it can still finish
    house.gates[0].set()
    await _spin(lambda: hass.states.get("update.a").state == "off")
    assert json.loads((await tool(client, "updates"))[0])["busy_with"] == "nothing"


async def test_backup_that_hangs(hass, mechanic, house, aioclient_mock, hass_client_no_auth, monkeypatch):  # noqa: F811
    client = await hass_client_no_auth()
    monkeypatch.setattr(updates, "BACKUP_SLOW", 0.1)
    monkeypatch.setattr(updates, "BACKUP_WITHIN", 0.3)
    house.how["backup"] = "hang"
    manager = NS(last_event=NS(manager_state="idle"), config=NS(data=NS(last_completed_automatic_backup=None)))
    hass.data["backup"] = manager
    await _start(client, house.ids)
    await _spin(lambda: house.log == ["backup"])
    manager.last_event = NS(manager_state="create_backup", stage="upload_to_agents")
    status = json.loads((await tool(client, "updates"))[0])
    assert "the backup before the updates" in status["busy_with"] and "backups are kept" in status["busy_with"]
    assert status["backup"]["busy"] is True
    await _done(mechanic)
    first, last = sent(aioclient_mock)
    assert first.startswith("⏳ The backup") and "sending it to where your backups are kept" in first
    assert "wasn't finished" in last or "didn't finish" in last
    assert "Not installed: A, B, C, D." in last and house.log == ["backup"]
    # The user can go on without one
    assert not (await _start(client, ["update.a"], backup=False))[1]
    await _done(mechanic)
    assert sent(aioclient_mock)[-1] == "✅ A is updated."


async def test_no_second_backup_within_an_hour(hass, mechanic, house, aioclient_mock, hass_client_no_auth, monkeypatch):  # noqa: F811
    client = await hass_client_no_auth()
    data = NS(last_completed_automatic_backup=dt_util.utcnow() - timedelta(minutes=5))
    manager = hass.data["backup"] = NS(last_event=NS(manager_state="idle"), config=NS(data=data))
    await _start(client, ["update.a"])
    await _done(mechanic)
    assert house.log == ["update.a"]
    data.last_completed_automatic_backup -= timedelta(hours=2)
    # A backup that someone else started is used too
    monkeypatch.setattr(updates, "BUSY_CHECK", 0.01)
    manager.last_event = NS(manager_state="create_backup", stage=None)
    await _start(client, ["update.b"])
    await asyncio.sleep(0.05)
    assert house.log == ["update.a"]
    data.last_completed_automatic_backup = dt_util.utcnow()
    manager.last_event = NS(manager_state="idle")
    await _done(mechanic)
    assert house.log == ["update.a", "update.b"]
    # And it says why a backup fails
    data.last_completed_automatic_backup = None
    house.how["backup"] = "disk full"
    await _start(client, ["update.c"])
    await _done(mechanic)
    assert "No backup could be made: disk full." in sent(aioclient_mock)[-1] and "update.c" not in house.log


async def test_stop(hass, mechanic, house, aioclient_mock, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    assert (await tool(client, "stop_updates"))[1]
    house.how["update.b"] = "hang"
    await _start(client, house.ids, backup=False)
    await _spin(lambda: "update.b" in house.log)
    assert not (await tool(client, "stop_updates"))[1]
    await _done(mechanic)
    assert sent(aioclient_mock)[-1] == (
        "✅ 1 of 4 updates are installed.\n⏳ B: stopped waiting. It may still finish by itself.\nNot installed: C, D.")
    # The next run isn't stopped
    await _start(client, ["update.c", "update.d"], backup=False)
    await _done(mechanic)
    assert sent(aioclient_mock)[-1].startswith("✅ 2 of 2")


async def test_restart_or_reload_in_the_middle(hass, mechanic, house, aioclient_mock, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    house.how["update.b"] = "hang"
    await _start(client, house.ids, backup=False)
    await _spin(lambda: "update.b" in house.log)
    await hass.config_entries.async_reload(mechanic.entry.entry_id)
    new = hass.data[DOMAIN]
    await new._check_update(None)
    assert new.stored["updating"] is None
    text = sent(aioclient_mock)[-1]
    assert "1 of 4" in text and "cut off by a restart" in text and "⏳ B" in text and "Not installed: C, D." in text
    # What an older version left behind, as on 1 January
    for state, words in (("on", "⏳ Old: I couldn't see"), ("off", "✅ Old is updated.")):
        hass.states.async_set("update.old", state)
        new.stored["updating"] = {"entity_id": "update.old", "name": "Old"}
        assert "Old" in new.busy()
        await new._check_update(None)
        assert sent(aioclient_mock)[-1].startswith(words) and new.busy() is None


async def test_refused_and_order(hass, mechanic, house, hass_client_no_auth):  # noqa: F811
    client = await hass_client_no_auth()
    entry = MockConfigEntry()
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, identifiers={("x", "1")})
    registry = er.async_get(hass)
    registry.async_get_or_create("lock", "x", "1", device_id=device.id)
    lock = registry.async_get_or_create("update", "x", "2", device_id=device.id).entity_id
    core = registry.async_get_or_create("update", "hassio", "core").entity_id
    for entity_id, more in {
        lock: {}, "update.by_hand": {"supported_features": 0}, "update.busy": {"in_progress": True},
        "update.own": {"release_url": "https://github.com/karst/ha-ai-mechanic"}, core: {"title": "Core"},
    }.items():
        hass.states.async_set(entity_id, "on", {"supported_features": 1, **more})
        if entity_id != core:
            assert (await _start(client, [entity_id]))[1], entity_id
    for ids in ([], ["light.x"], [f"update.x{n}" for n in range(60)]):
        assert (await _start(client, ids))[1]
    status = json.loads((await tool(client, "updates"))[0])
    assert {w["entity_id"] for w in status["waiting"] if "not_from_here" in w} == {lock, "update.by_hand", "update.busy"}
    assert "update.own" not in json.dumps(status)
    # What restarts Home Assistant goes last
    await _start(client, [core, "update.a"], backup=False)
    await _done(mechanic)
    assert house.log == ["update.a", core]
