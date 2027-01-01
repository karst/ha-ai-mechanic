"""Tests for AI Mechanic."""

import asyncio
from datetime import timedelta
import json
import logging
import sys
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockModule,
    async_fire_time_changed,
    async_mock_service,
    mock_integration,
    mock_platform,
)
import yaml

from custom_components.ai_mechanic import fixes
from custom_components.ai_mechanic.const import DOMAIN
from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

KEY = "test-key"
API = "https://api.telegram.org/botT/sendMessage"


@pytest.fixture
async def mechanic(hass, aioclient_mock):
    aioclient_mock.post(API, json={"ok": True})
    entry = MockConfigEntry(
        domain=DOMAIN, data={"bot_token": "T", "chat_id": "1", "key": KEY}
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return hass.data[DOMAIN]


@pytest.fixture(autouse=True)
def _clean_handlers():
    yield
    config_entries.HANDLERS.pop("demo_x", None)


def sent(aioclient_mock):
    return [c[2]["text"] for c in aioclient_mock.mock_calls if "telegram" in str(c[1])]


@pytest.fixture
async def automations(hass, tmp_path):
    hass.config.config_dir = str(tmp_path)
    items = [
        {
            "id": "1",
            "alias": "Hall lights",
            "triggers": [{"trigger": "state", "entity_id": "binary_sensor.hall_motoin"}],
            "actions": [{"action": "light.turn_on", "target": {"entity_id": "light.hall"}}],
        },
        {
            "id": "2",
            "alias": "Front door",
            "triggers": [{"trigger": "state", "entity_id": "binary_sensor.hall_motoin"}],
            "actions": [{"action": "lock.unlock", "target": {"entity_id": "lock.front"}}],
        },
    ]
    path = tmp_path / "automations.yaml"
    path.write_text(yaml.safe_dump(items))
    (tmp_path / "configuration.yaml").write_text("automation: !include automations.yaml\n")
    hass.states.async_set("binary_sensor.hall_motion", "off")
    hass.states.async_set("light.hall", "off")
    hass.states.async_set("lock.front", "locked")
    assert await async_setup_component(hass, "automation", {"automation": items})
    await hass.async_block_till_done()
    return path


async def rpc(client, method, params=None, key=KEY):
    return await client.post(
        "/api/ai_mechanic/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {key}"},
    )


async def tool(client, name, /, **args):
    result = (await (await rpc(client, "tools/call", {"name": name, "arguments": args})).json())["result"]
    return result["content"][0]["text"], result["isError"]


async def test_report_is_short_and_never_repeats(hass, mechanic, aioclient_mock):
    assert await mechanic.async_report() is None  # quiet when all is well
    for i in range(7):
        hass.states.async_set(
            f"sensor.b{i}", "9", {"device_class": "battery", "friendly_name": f"Sensor {i}"}
        )
    hass.states.async_set("sensor.ok", "80", {"device_class": "battery"})
    hass.states.async_set("sensor.unknown", "unknown", {"device_class": "battery"})
    text = await mechanic.async_report()
    assert text.startswith("7 things today\n1. 🔋 Sensor")
    assert "…and 2 more" in text and len(text.splitlines()) == 7
    assert sent(aioclient_mock) == [text]
    assert await mechanic.async_report() is None  # not again
    hass.states.async_set("sensor.b0", "3", {"device_class": "battery", "friendly_name": "Sensor 0"})
    assert "Sensor 0" in await mechanic.async_report()  # worse
    hass.states.async_set("sensor.b0", "100", {"device_class": "battery"})
    assert (await mechanic.async_report()).startswith("✅ Solved: Sensor 0")


async def test_daily_time(hass, mechanic, freezer):
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    freezer.move_to("2027-01-05 08:00:00+00:00")
    await hass.config_entries.async_reload(mechanic.entry.entry_id)
    with patch("custom_components.ai_mechanic.mechanic.Mechanic.async_report") as report:
        freezer.move_to("2027-01-05 08:59:00+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert not report.called
        freezer.move_to("2027-01-05 09:00:01+00:00")
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert report.call_count == 1


async def test_urgent_sensor_once_then_solved(hass, mechanic, aioclient_mock, freezer):
    attrs = {"device_class": "moisture", "friendly_name": "Kitchen leak"}
    hass.states.async_set("binary_sensor.leak", "unavailable", attrs)
    await mechanic._watch(None)
    assert not sent(aioclient_mock)
    freezer.tick(700)
    await mechanic._watch(None)
    await mechanic._watch(None)
    assert len(sent(aioclient_mock)) == 1 and "🚨 Kitchen leak" in sent(aioclient_mock)[0]
    assert await mechanic.async_report() is None
    hass.states.async_set("binary_sensor.leak", "off", attrs)
    await mechanic._watch(None)
    assert sent(aioclient_mock)[-1].startswith("✅ Solved")


async def test_claude_stops_and_returns(hass, mechanic, aioclient_mock, hass_client_no_auth):
    client = await hass_client_no_auth()
    mechanic._heard_claude -= 4000
    await mechanic._watch(None)
    assert not sent(aioclient_mock)  # never connected yet
    headers = {"Authorization": f"Bearer {KEY}"}
    assert (await client.post("/api/ai_mechanic/heartbeat", headers=headers)).status == 200
    mechanic._heard_claude -= 4000
    await mechanic._watch(None)
    await mechanic._watch(None)
    assert len(sent(aioclient_mock)) == 1 and "Claude has stopped" in sent(aioclient_mock)[0]
    await client.post("/api/ai_mechanic/heartbeat", headers=headers)
    assert sent(aioclient_mock)[-1] == "✅ Claude is back."


async def _broken(hass, results, protected=False):
    # Newer versions of Home Assistant want None instead of True.
    success = True if (MAJOR_VERSION, MINOR_VERSION) < (2026, 11) else None

    async def setup(hass, entry):
        if not results.pop(0):
            raise ConfigEntryError("no connection")
        return success

    async def unload(hass, entry):
        return success

    mock_integration(hass, MockModule("demo_x", async_setup_entry=setup, async_unload_entry=unload))
    mock_platform(hass, "demo_x.config_flow", None)
    entry = MockConfigEntry(domain="demo_x", title="Hue")
    entry.add_to_hass(hass)
    if protected:
        er.async_get(hass).async_get_or_create("lock", "demo_x", "l", config_entry=entry)
    config_entries.HANDLERS["demo_x"] = config_entries.ConfigFlow
    await hass.config_entries.async_setup(entry.entry_id)
    return entry


async def test_small_fix_runs_by_itself(hass, mechanic):
    entry = await _broken(hass, [False, True])
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert await mechanic.async_report() == "✅ Hue was reloaded and works again."
    assert entry.state is ConfigEntryState.LOADED


async def test_small_fix_fails(hass, mechanic):
    await _broken(hass, [False, False, False])
    assert "1. 🔧 demo_x (Hue) isn't working. Fix it?" in await mechanic.async_report()


async def test_never_reloads_locks(hass, mechanic):
    entry = await _broken(hass, [False, True], protected=True)
    assert await mechanic.async_report() == "1 thing today\n1. 🔧 demo_x (Hue) isn't working."
    with pytest.raises(fixes.FixError):
        await fixes.reload_integration(hass, entry.entry_id)


async def test_offline_devices(hass, mechanic, freezer):
    entry = await _broken(hass, [True])
    devices, entities = dr.async_get(hass), er.async_get(hass)
    for i in range(5):
        device = devices.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("demo_x", str(i))}, name=f"Plug {i}"
        )
        e = entities.async_get_or_create("switch", "demo_x", str(i), config_entry=entry, device_id=device.id)
        hass.states.async_set(e.entity_id, "unavailable" if i else "on")
    assert await mechanic.async_scan_now() == []
    freezer.tick(4000)
    assert [p.title for p in await mechanic.async_scan_now()] == ["4 Hue devices are offline."]


async def test_key_is_required(hass, mechanic, hass_client_no_auth):
    client = await hass_client_no_auth()
    for key in ("", "wrong", KEY + "x", "é"):
        assert (await rpc(client, "tools/list", key=key)).status == 401
    assert (await client.post("/api/ai_mechanic/heartbeat")).status == 401
    await hass.config_entries.async_unload(mechanic.entry.entry_id)
    assert (await rpc(client, "tools/list")).status == 503


async def test_mcp_basics(hass, mechanic, hass_client_no_auth):
    client = await hass_client_no_auth()
    init = await (await rpc(client, "initialize", {"protocolVersion": "2025-06-18"})).json()
    assert init["result"]["protocolVersion"] == "2025-06-18"
    names = {t["name"] for t in (await (await rpc(client, "tools/list")).json())["result"]["tools"]}
    assert "update_automation" in names and len(names) == 60
    assert (await tool(client, "scan"))[0] == "No problems."
    assert (await tool(client, "details", number=4))[1]
    assert (await tool(client, "nope"))[1]
    assert (await tool(client, "details"))[1]


async def _use_files(path):
    return patch(
        "homeassistant.config.load_yaml_config_file",
        side_effect=lambda *a, **k: {"automation": yaml.safe_load(path.read_text())},
    )


async def test_fix_renamed_sensor_and_undo(hass, mechanic, automations, hass_client_no_auth):
    client = await hass_client_no_auth()
    text = await mechanic.async_report()
    assert '"Hall lights" uses something that no longer exists. Fix it?' in text
    number = next(l.split(".")[0] for l in text.splitlines() if "Hall" in l)
    details, _ = await tool(client, "details", number=int(number))
    assert "binary_sensor.hall_motion" in details  # suggests the right one
    before = automations.read_text()
    args = {"old": "binary_sensor.hall_motoin", "new": "binary_sensor.hall_motion"}
    with await _use_files(automations):
        message, failed = await tool(client, "replace_entity", entity_id="automation.hall_lights", **args)
        assert not failed, message
        saved = yaml.safe_load(automations.read_text())
        assert saved[0]["triggers"][0]["entity_id"] == "binary_sensor.hall_motion"
        assert saved[1] == yaml.safe_load(before)[1]
        # Off limits, even for a harmless looking change
        message, failed = await tool(client, "replace_entity", entity_id="automation.front_door", **args)
        assert failed and "off limits" in message
        message, failed = await tool(client, "undo")
        assert not failed, message
    assert yaml.safe_load(automations.read_text()) == yaml.safe_load(before)
    assert (await tool(client, "undo"))[1]


@pytest.mark.parametrize(
    "action",
    [
        {"action": "lock.unlock", "target": {"entity_id": "lock.front"}},
        {"action": "alarm_control_panel.alarm_disarm"},
        {"device_id": "abc", "domain": "lock", "type": "unlock"},
        {"action": "{{ 'lock' }}.{{ 'unlock' }}"},
        {"action": "shell_command.x"},
        {"action": "homeassistant.turn_on", "target": {"entity_id": "LOCK.front"}},
    ],
)
async def test_cannot_add_forbidden_actions(hass, mechanic, automations, action):
    before = automations.read_text()
    config = {"alias": "Hall lights", "triggers": [], "actions": [action]}
    with pytest.raises(fixes.FixError, match="off limits"):
        await fixes.update_automation(hass, "automation.hall_lights", config)
    assert automations.read_text() == before


async def test_invalid_or_secret_automation_is_refused(hass, mechanic, automations):
    before = automations.read_text()
    with pytest.raises(fixes.FixError):
        await fixes.update_automation(hass, "automation.hall_lights", {"alias": "x", "triggers": 5, "nonsense": 1})
    assert automations.read_text() == before
    automations.write_text(before + "\n# !secret x")
    with pytest.raises(fixes.FixError, match="by hand"):
        await fixes.get_automation(hass, "automation.hall_lights")


async def test_updates(hass, mechanic, aioclient_mock, hass_client_no_auth):
    client = await hass_client_no_auth()
    hass.states.async_set("update.a", "on", {"title": "Core", "latest_version": "2", "supported_features": 9})
    hass.states.async_set("update.b", "on", {"title": "Plug", "latest_version": "2", "supported_features": 1})
    assert "2 updates are waiting" in await mechanic.async_report()
    install = async_mock_service(hass, "update", "install")
    with patch("custom_components.ai_mechanic.updates.Updates._confirmed", return_value=True):
        assert not (await tool(client, "install_update", entity_id="update.a"))[1]
        await hass.async_block_till_done(wait_background_tasks=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert install[0].data == {"entity_id": "update.a", "backup": True}
    assert sent(aioclient_mock)[-1] == "✅ Core is updated."
    # No backup possible: nothing is installed
    await tool(client, "install_update", entity_id="update.b")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(install) == 1 and "No backup" in sent(aioclient_mock)[-1]
    assert (await tool(client, "install_update", entity_id="light.x"))[1]


async def test_log_errors_and_repairs(hass, mechanic):
    from homeassistant.helpers import issue_registry as ir

    assert await async_setup_component(hass, "system_log", {})
    logging.getLogger("homeassistant.components.tuya.x").error("token bad")
    await hass.async_block_till_done()
    ir.async_create_issue(hass, "tuya", "old", is_fixable=False, severity=ir.IssueSeverity.ERROR, translation_key="nope")
    titles = [p.title for p in await mechanic.async_scan_now()]
    assert titles[0].endswith("See Settings > Repairs.")
    assert "tuya logged 1 error." in titles


async def test_setup_flow_and_options(hass, aioclient_mock):
    aioclient_mock.post(API, status=401)
    flow = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    data = {"bot_token": "T", "chat_id": "1"}
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], data)
    assert flow["errors"] == {"base": "telegram"}
    aioclient_mock.clear_requests()
    aioclient_mock.post(API, json={"ok": True})
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], data)
    assert flow["step_id"] == "key"
    flow = await hass.config_entries.flow.async_configure(flow["flow_id"], {})
    await hass.async_block_till_done()
    entry = flow["result"]
    assert entry.state is ConfigEntryState.LOADED and len(entry.data["key"]) > 40
    options = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        options["flow_id"],
        {"daily_scan": False, "scan_time": "10:00:00", "battery_threshold": 20, "auto_fix": False, "auto_update": False},
    )
    await hass.async_block_till_done()
    assert entry.options["battery_threshold"] == 20 and entry.state is ConfigEntryState.LOADED
    await hass.services.async_call("button", "press", {"entity_id": "button.ai_mechanic_scan_now"}, blocking=True)
    assert sent(aioclient_mock)[-1] == "✅ No problems found."
    assert hass.states.get("sensor.ai_mechanic_problems").state == "0"


async def test_ignore_batteries(hass, mechanic, hass_client_no_auth):
    client = await hass_client_no_auth()
    for name in ("Google Maps Cherry Bomb", "Living Room TRV 3"):
        hass.states.async_set(
            f"sensor.{name.lower().replace(' ', '_')}", "4",
            {"device_class": "battery", "friendly_name": name},
        )
    hass.states.async_set("sensor.unrelated", "1")
    assert "Google Maps" in await mechanic.async_report()
    text, failed = await tool(client, "ignore", what="battery", text="google maps")
    assert not failed, text
    text, _ = await tool(client, "scan")
    assert "Google Maps" not in text and "TRV 3" in text
    assert await mechanic.async_report() is None  # not announced as solved
    await hass.config_entries.async_reload(mechanic.entry.entry_id)  # survives restart
    mechanic = hass.data[DOMAIN]
    assert "google maps" in (await tool(client, "ignored"))[0]
    assert (await tool(client, "ignore", what="battery", text=" a "))[1]
    assert (await tool(client, "ignore", what="safety", text="leak"))[1]
    assert (await tool(client, "unignore", number=9))[1]
    assert not (await tool(client, "unignore", number=1))[1]
    assert "Google Maps" in (await tool(client, "scan"))[0]


async def test_safety_is_never_ignored(hass, mechanic, freezer):
    await mechanic.async_ignore("any", "Kitchen leak")
    hass.states.async_set(
        "binary_sensor.leak", "unavailable",
        {"device_class": "moisture", "friendly_name": "Kitchen leak"},
    )
    freezer.tick(700)
    assert "🚨 Kitchen leak" in await mechanic.async_report()


async def test_scan_shows_five_unless_asked(hass, mechanic, hass_client_no_auth):
    client = await hass_client_no_auth()
    for i in range(8):
        hass.states.async_set(f"sensor.b{i}", "9", {"device_class": "battery", "friendly_name": f"S{i}"})
    short, _ = await tool(client, "scan")
    assert len(short.splitlines()) == 6 and "3 less important" in short
    assert len((await tool(client, "scan", all=True))[0].splitlines()) == 8
    assert len((await tool(client, "last_list"))[0].splitlines()) == 6
    assert not (await tool(client, "details", number=8))[1]


async def test_bluetooth_is_one_problem(hass, mechanic):
    mock_integration(hass, MockModule("bluetooth"))
    mock_integration(hass, MockModule("ble_x", dependencies=["bluetooth_adapters"]))
    mock_integration(hass, MockModule("other_x"))
    entries = [("bluetooth", "UB500")] + [("ble_x", f"H{i}") for i in range(5)]
    entries += [("other_x", "192.168.178.139"), ("other_x", "b")]
    for domain, title in entries:
        MockConfigEntry(domain=domain, title=title, state=ConfigEntryState.SETUP_RETRY).add_to_hass(hass)
    titles = [p.title for p in await mechanic.async_scan_now()]
    assert titles == [
        "Bluetooth adapter UB500 isn't working, and neither are 5 Bluetooth devices.",
        "other_x: 2 connections aren't working.",
    ]
    await mechanic.async_ignore("integration", "192.168")
    assert mechanic.problems[-1].title == "other_x (b) isn't working."


async def test_maintenance_controls(hass, mechanic, hass_client_no_auth):
    client = await hass_client_no_auth()
    entry = await _broken(hass, [True])
    devices, entities = dr.async_get(hass), er.async_get(hass)
    config = er.EntityCategory.CONFIG

    def add(device_name, domain, name, category=config, **attrs):
        device = devices.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("demo_x", device_name)}, name=device_name
        )
        e = entities.async_get_or_create(
            domain, "demo_x", f"{device_name}{name}", config_entry=entry, device_id=device.id,
            original_name=name, entity_category=category,
        )
        hass.states.async_set(e.entity_id, "off", {"friendly_name": f"{device_name} {name}", **attrs})
        return e.entity_id

    calibrate = add("Living Room TRV 3", "button", "Calibrate")
    mode = add("Living Room TRV 3", "select", "Mode", options=["a", "b", "factory reset"])
    child = add("Living Room TRV 3", "switch", "Valve detection")
    refused = [
        add("Living Room TRV 3", "button", "Factory reset"),
        add("Living Room TRV 3", "button", "Boost", category=None),
        add("Garage", "button", "Open", category=None),
        add("Front door", "button", "Calibrate"),
        "light.nothing",
    ]
    add("Front door", "lock", "Lock", category=None)
    found, _ = await tool(client, "device_controls", name="living trv 3")
    assert calibrate in found and mode in found and child in found
    assert not any(r in found for r in refused)
    press = async_mock_service(hass, "button", "press")
    select = async_mock_service(hass, "select", "select_option")
    switch = async_mock_service(hass, "switch", "turn_on")
    assert not (await tool(client, "use_control", entity_id=calibrate))[1]
    assert press[0].data == {"entity_id": calibrate}
    assert not (await tool(client, "use_control", entity_id=mode, option="b"))[1]
    assert not (await tool(client, "use_control", entity_id=child, option="on"))[1]
    for option in ("factory reset", "c", None):
        assert (await tool(client, "use_control", entity_id=mode, option=option))[1]
    for entity_id in refused:
        assert (await tool(client, "use_control", entity_id=entity_id))[1], entity_id
    assert (len(press), len(select), len(switch)) == (1, 1, 1)


COMMIT = "a" * 40
URL = "https://api.github.com/repos/karst/ha-ai-mechanic/commits/stable"


async def test_updates_itself_then_asks(hass, mechanic, aioclient_mock):
    install = async_mock_service(hass, "update", "install")
    aioclient_mock.get(URL, text=COMMIT)
    await mechanic._update_self(None)
    assert not install  # not installed through the Marketplace
    repo = "https://github.com/karst/ha-ai-mechanic"
    hass.states.async_set("update.mech", "on", {"release_url": repo, "installed_version": "bbbbbbb"})
    assert await mechanic.async_scan_now() == []  # not reported as a normal update
    with patch("custom_components.ai_mechanic.mechanic.async_hot_reload", return_value=False):
        await mechanic._update_self(None)
        await mechanic._update_self(None)
    assert [c.data for c in install] == [{"entity_id": "update.mech", "version": "aaaaaaa"}]
    assert len(sent(aioclient_mock)) == 1 and 'Say "restart"' in sent(aioclient_mock)[0]


async def test_no_update_when_current_or_github_fails(hass, mechanic, aioclient_mock):
    install = async_mock_service(hass, "update", "install")
    repo = "https://github.com/karst/ha-ai-mechanic"
    hass.states.async_set("update.mech", "off", {"release_url": repo, "installed_version": "aaaaaaa"})
    hass.states.async_set("update.copy", "on", {"release_url": repo + "-evil", "installed_version": "b"})
    aioclient_mock.get(URL, text=COMMIT)
    await mechanic._update_self(None)
    hass.states.async_set("update.mech", "on", {"release_url": repo, "installed_version": "bbbbbbb"})
    for reply in ({"status": 404, "text": COMMIT}, {"text": "<html>"}, {"exc": TimeoutError()}):
        aioclient_mock.clear_requests()
        aioclient_mock.get(URL, **reply)
        await mechanic._update_self(None)
    assert not install


async def test_restart(hass, mechanic, aioclient_mock, freezer, hass_client_no_auth):
    client = await hass_client_no_auth()
    restart = async_mock_service(hass, "homeassistant", "restart")
    check = "custom_components.ai_mechanic.mechanic.async_check_ha_config_file"
    with patch(check, return_value="bad yaml"):
        text, failed = await tool(client, "restart_home_assistant")
    assert failed and "bad yaml" in text
    with patch(check, return_value=None):
        assert not (await tool(client, "restart_home_assistant"))[1]
    assert not restart
    freezer.tick(6)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(restart) == 1
    await mechanic._back(None)
    assert sent(aioclient_mock)[-1] == "✅ Home Assistant is running again."


MODULE = "custom_components.ai_mechanic"


@pytest.fixture
def _keep_modules():
    """Later tests should get the modules they imported."""
    from custom_components.ai_mechanic import hot_reload

    old = {k: v for k, v in sys.modules.items() if k == MODULE or k.startswith(f"{MODULE}.")}
    yield
    hot_reload._put_back(old)


async def _update(hass, aioclient_mock):
    async_mock_service(hass, "update", "install")
    aioclient_mock.get(URL, text=COMMIT)
    hass.states.async_set(
        "update.mech", "on",
        {"release_url": "https://github.com/karst/ha-ai-mechanic", "installed_version": "bbbbbbb"},
    )
    await hass.data[DOMAIN]._update_self(None)
    await hass.async_block_till_done()


async def test_updates_without_restart(hass, mechanic, aioclient_mock, hass_client_no_auth, _keep_modules):
    from homeassistant.helpers import issue_registry as ir

    client = await hass_client_no_auth()
    await mechanic.async_ignore("battery", "Google Maps")
    for domain in (DOMAIN, "other"):
        ir.async_create_issue(
            hass, "marketplace", f"restart_required_{domain}", issue_domain=domain,
            is_fixable=True, severity=ir.IssueSeverity.WARNING, translation_key="restart_required",
        )
    await _update(hass, aioclient_mock)
    new = hass.data[DOMAIN]
    assert type(new) is not type(mechanic)  # really new code
    assert type(new) is sys.modules[f"{MODULE}.mechanic"].Mechanic
    assert mechanic.entry.state is ConfigEntryState.LOADED
    assert sent(aioclient_mock) == ["⬆️ I updated myself. No restart needed."]
    # Same address and key, new code, nothing forgotten
    assert "Google Maps" in (await tool(client, "ignored"))[0]
    assert (await rpc(client, "tools/list", key="wrong")).status == 401
    issues = {i[1] for i in ir.async_get(hass).issues}
    assert issues == {"restart_required_other"}
    await hass.services.async_call("button", "press", {"entity_id": "button.ai_mechanic_scan_now"}, blocking=True)
    assert new.last_scan and hass.states.get("sensor.ai_mechanic_problems").state == "1"
    options = await hass.config_entries.options.async_init(mechanic.entry.entry_id)
    assert options["step_id"] == "init"


@pytest.mark.parametrize("fault", ["import", "setup", "shell", "manifest"])
async def test_bad_update_keeps_old_version(hass, mechanic, aioclient_mock, hass_client_no_auth, _keep_modules, fault):
    from custom_components.ai_mechanic import hot_reload

    client = await hass_client_no_auth()
    real_import, real_same = hot_reload._import_new, hot_reload._same_base

    async def broken(*_args):
        raise ValueError("broken")

    def importer(folder):
        old = real_import(folder)
        if fault == "import":
            hot_reload._put_back(old)
            raise SyntaxError("broken")
        if fault == "setup":
            sys.modules[MODULE].async_setup_entry = broken
        if fault == "shell":
            sys.modules[f"{MODULE}.const"].SHELL_VERSION = 99
        return old

    with (
        patch.object(hot_reload, "_import_new", importer),
        patch.object(hot_reload, "_same_base", lambda *a: fault != "manifest" and real_same(*a)),
    ):
        await _update(hass, aioclient_mock)
    assert type(hass.data[DOMAIN]) is type(mechanic)  # still the old code
    assert mechanic.entry.state is ConfigEntryState.LOADED
    assert len(sent(aioclient_mock)) == 1 and 'Say "restart"' in sent(aioclient_mock)[0]
    assert not (await tool(client, "scan"))[1]
    await hass.data[DOMAIN]._update_self(None)
    assert len(sent(aioclient_mock)) == 1  # doesn't nag


def test_versions_match():
    from pathlib import Path

    from custom_components.ai_mechanic.const import VERSION

    manifest = Path(__file__).parent.parent / "custom_components/ai_mechanic/manifest.json"
    assert json.loads(manifest.read_text())["version"] == VERSION


@pytest.fixture
async def boards(hass, mechanic):
    """Real dashboards, set up before AI Mechanic is started again."""
    assert await async_setup_component(hass, "lovelace", {})
    from homeassistant.components.lovelace.const import LOVELACE_DATA
    from homeassistant.components.lovelace.dashboard import LovelaceStorage

    boards = hass.data[LOVELACE_DATA].dashboards
    for path, config in {
        "my-phone": {"views": [{"title": "Home", "type": "sections", "sections": []}, {"title": "Old", "cards": []}, {"type": "panel", "cards": []}]},
        "auto-made": {"strategy": {"type": "home"}},
        "un-touched": None,
    }.items():
        boards[path] = LovelaceStorage(hass, {"id": path, "url_path": path, "title": path})
        if config:
            await boards[path].async_save(config)
    hass.states.async_set("sensor.living_temp", "21", {"friendly_name": "Living room temperature"})
    hass.states.async_set("lock.front", "locked")
    await hass.config_entries.async_reload(mechanic.entry.entry_id)
    return boards


CARD = {"type": "tile", "entity": "sensor.living_temp"}


async def test_try_change_publish_and_undo_card(hass, boards, hass_client_no_auth):
    client = await hass_client_no_auth()
    assert "ai-experiments" not in boards  # nothing until it's used
    assert "sensor.living_temp" in (await tool(client, "find_entities", query="temperature living"))[0]
    text, failed = await tool(client, "try_card", title="Temperature", card=CARD)
    assert not failed and "Experiments" in text, text
    await tool(client, "try_card", title="Second", card=CARD)
    text, _ = await tool(client, "try_card", title="Graph", card={"type": "gauge", **{"entity": "sensor.living_temp"}}, replace=1)
    config = await boards["ai-experiments"].async_load(False)
    sections = config["views"][0]["sections"]
    assert [s["cards"][0]["heading"] for s in sections] == ["1. Graph", "2. Second"]

    # The user's own edit is what gets published
    config = {**config}
    config["views"][0]["sections"][0]["cards"][1]["name"] = "Edited by me"
    await boards["ai-experiments"].async_save(config)
    listed = (await tool(client, "list_dashboards"))[0]
    assert "my-phone" in listed and "ai-experiments" not in listed and "Take control" in listed
    before = await boards["my-phone"].async_load(False)
    where = {"summary": "x", "number": 1, "dashboard": "my-phone"}
    assert not (await tool(client, "publish_card", view=1, **where))[1]
    views = (await boards["my-phone"].async_load(False))["views"]
    assert views[0]["sections"][0]["cards"][0]["name"] == "Edited by me"
    assert not (await tool(client, "undo"))[1]
    assert await boards["my-phone"].async_load(False) == before
    assert not (await tool(client, "publish_card", view=2, **where))[1]
    assert len((await boards["my-phone"].async_load(False))["views"][1]["cards"]) == 1

    # Places where a card would break something
    for change in ({"view": 3}, {"view": 9}, {"dashboard": "auto-made"}, {"dashboard": "un-touched"},
                   {"dashboard": "ai-experiments"}, {"dashboard": "nope"}, {"number": 8}):
        assert (await tool(client, "publish_card", **{**where, "view": 1, **change}))[1], change
    assert (await boards["auto-made"].async_load(False)) == {"strategy": {"type": "home"}}

    assert not (await tool(client, "remove_card", number=1))[1]
    assert "Second" in (await tool(client, "experiments"))[0]
    assert "Graph" not in (await tool(client, "experiments"))[0]


async def test_experiments_survive_reload(hass, boards, mechanic, hass_client_no_auth):
    from homeassistant.components import frontend

    client = await hass_client_no_auth()
    await tool(client, "try_card", title="Temperature", card=CARD)
    await hass.config_entries.async_unload(mechanic.entry.entry_id)
    assert "ai-experiments" not in boards
    assert not frontend.async_panel_exists(hass, "ai-experiments")
    await hass.config_entries.async_setup(mechanic.entry.entry_id)
    assert frontend.async_panel_exists(hass, "ai-experiments")
    assert "Temperature" in (await tool(client, "experiments"))[0]


@pytest.mark.parametrize(
    "card",
    [
        {"type": "tile", "entity": "lock.front"},
        {"type": "alarm-panel", "entity": "sensor.living_temp"},
        {"type": "button", "tap_action": {"action": "perform-action", "perform_action": "lock.unlock"}},
        {"type": "button", "tap_action": {"action": "perform-action", "perform_action": "hassio.host_shutdown"}},
        {"type": "picture", "image": "https://evil.example/{{ states('sensor.living_temp') }}"},
        {"type": "markdown", "content": "![x](//evil.example/x)"},
        {"type": "vertical-stack", "cards": [{"type": "iframe", "url": "/local/x"}]},
        {"type": "tile", "entity": "sensor.nope"},
        {"type": "entities", "entities": [{"entity": "sensor.nope"}]},
        {"entity": "sensor.living_temp"},
        "tile",
        {"type": "markdown", "content": "x" * 30000},
    ],
)
async def test_bad_cards_are_refused(hass, boards, hass_client_no_auth, card):
    client = await hass_client_no_auth()
    assert (await tool(client, "try_card", title="x", card=card))[1]
    assert "ai-experiments" not in boards


async def test_changelog_once_in_daily_report(hass, mechanic, aioclient_mock):
    from custom_components.ai_mechanic.changelog import CHANGES, changes_since
    from custom_components.ai_mechanic.const import VERSION

    assert next(iter(CHANGES)) == VERSION and CHANGES[VERSION]
    assert await mechanic.async_report() is None  # new installation
    mechanic._data["told_version"] = "0.4.0"
    text = await mechanic.async_report()
    assert text.startswith("🆕 New in AI Mechanic:\n• ") and "more. Ask me" in text
    assert len(text.splitlines()) == 7
    everything = changes_since("0.4.0")
    assert CHANGES["0.5.0"][0] in everything and CHANGES["0.4.0"][0] not in everything
    assert await mechanic.async_report() is None
    assert changes_since(None) == CHANGES[VERSION]


NEW = {
    "alias": "Washing machine done",
    "triggers": [{"trigger": "state", "entity_id": "binary_sensor.hall_motion", "to": "on"}],
    "actions": [{"action": "ai_mechanic.send_message", "data": {"message": "Hall is {{ states('light.hall') }}."}}],
}


async def test_new_automation_reports_without_ai(hass, mechanic, automations, aioclient_mock, hass_client_no_auth):
    client = await hass_client_no_auth()
    before = yaml.safe_load(automations.read_text())
    with await _use_files(automations):
        text, failed = await tool(client, "create_automation", summary="x", config=NEW)
        assert not failed, text
        saved = yaml.safe_load(automations.read_text())
        assert saved[:2] == before and saved[2]["id"].startswith("ai_mechanic_")
        assert "Washing machine done" in (await tool(client, "my_automations"))[0]
        hass.states.async_set("binary_sensor.hall_motion", "on")
        await hass.async_block_till_done()
        assert sent(aioclient_mock) == ["Hall is off."]
        assert not (await tool(client, "undo"))[1]
        assert yaml.safe_load(automations.read_text()) == before
        assert (await tool(client, "my_automations"))[0] == "[]"
        # Remove works for its own automations only
        await tool(client, "create_automation", summary="x", config=NEW)
        text, failed = await tool(client, "remove_automation", entity_id="automation.hall_lights")
        assert failed and "only remove automations that I made" in text
        own = json.loads((await tool(client, "my_automations"))[0])[0]["entity_id"]
        assert not (await tool(client, "remove_automation", entity_id=own))[1]
    assert yaml.safe_load(automations.read_text()) == before


@pytest.mark.parametrize(
    "change",
    [
        {"alias": ""},
        {"triggers": []},
        {"triggers": [{"trigger": "state", "entity_id": "sensor.nope"}]},
        {"triggers": 5},
        {"actions": [{"action": "lock.unlock", "target": {"entity_id": "lock.front"}}]},
        {"actions": [{"action": "shell_command.x"}]},
        {"actions": [{"action": "ai_mechanic.send_message_x"}]},
        {"actions": [{"nonsense": 1}]},
    ],
)
async def test_bad_new_automation_is_refused(hass, mechanic, automations, hass_client_no_auth, change):
    client = await hass_client_no_auth()
    before = automations.read_text()
    assert (await tool(client, "create_automation", summary="x", config={**NEW, **change}))[1]
    assert automations.read_text() == before


async def test_automation_that_does_not_load_is_taken_out(hass, mechanic, automations):
    before = yaml.safe_load(automations.read_text())
    with patch(  # as if configuration.yaml doesn't include automations.yaml
        "homeassistant.config.load_yaml_config_file", side_effect=lambda *a, **k: {}
    ), pytest.raises(fixes.FixError, match="taken out"):
        await fixes.create_automation(hass, NEW)
    assert yaml.safe_load(automations.read_text()) == before


async def test_automation_messages_are_limited(hass, mechanic, aioclient_mock):
    for n in range(30):
        await hass.services.async_call(DOMAIN, "send_message", {"message": str(n)}, blocking=True)
    texts = sent(aioclient_mock)
    assert len(texts) == 20 and "20 messages" in texts[-1] and "20 messages" not in texts[-2]
    mechanic._message_times.clear()
    await hass.services.async_call(DOMAIN, "send_message", {"message": "again"}, blocking=True)
    assert sent(aioclient_mock)[-1] == "again"
    await hass.config_entries.async_unload(mechanic.entry.entry_id)
    assert not hass.services.has_service(DOMAIN, "send_message")


async def test_read_and_replace_existing_card(hass, boards, hass_client_no_auth):
    client = await hass_client_no_auth()
    old = {"type": "entities", "title": "Containers", "entities": ["sensor.gone"]}
    locks = {"type": "tile", "entity": "lock.front"}
    await boards["my-phone"].async_save(
        {"views": [{"title": "Resources", "type": "sections", "sections": [{"cards": [{"type": "heading"}, old]}, {"cards": [locks]}]}]}
    )
    before = json.loads(json.dumps(await boards["my-phone"].async_load(False)))
    view = {"dashboard": "my-phone", "view": 1}
    cards = json.loads((await tool(client, "read_view", **view))[0])["cards"]
    assert [c["card"] for c in cards] == [1, 2, 3] and cards[1]["config"] == old
    assert json.loads((await tool(client, "read_view", card=2, **view))[0])["config"] == old
    for wrong in ({"view": 5}, {"card": 9}, {"dashboard": "un-touched"}, {"dashboard": "nope"}):
        assert (await tool(client, "read_view", **{**view, **wrong}))[1], wrong

    await tool(client, "try_card", title="Better", card=CARD)
    publish = {"summary": "x", "number": 1, **view}
    assert (await tool(client, "publish_card", replace=3, **publish))[1]  # has a lock
    assert (await tool(client, "publish_card", replace=9, **publish))[1]
    assert await boards["my-phone"].async_load(False) == before
    assert not (await tool(client, "publish_card", replace=2, **publish))[1]
    sections = (await boards["my-phone"].async_load(False))["views"][0]["sections"]
    assert sections[0]["cards"][1] == CARD and len(sections) == 2
    assert not (await tool(client, "undo"))[1]
    assert await boards["my-phone"].async_load(False) == before


async def test_big_view_is_shortened(hass, boards, hass_client_no_auth):
    client = await hass_client_no_auth()
    cards = [{"type": "markdown", "title": f"T{i}", "content": "x" * 1000} for i in range(50)]
    await boards["my-phone"].async_save({"views": [{"cards": cards}]})
    text, _ = await tool(client, "read_view", dashboard="my-phone", view=1)
    assert len(text) < 5000 and "T49" in text and "Shortened" in text


async def _beat(client, **body):
    r = await client.post("/api/ai_mechanic/heartbeat", json=body, headers={"Authorization": f"Bearer {KEY}"})
    assert r.status == 200
    return (await r.json())["version"]


async def test_both_sides_pull_each_other(hass, mechanic, aioclient_mock, hass_client_no_auth):
    from custom_components.ai_mechanic.const import VERSION

    client = await hass_client_no_auth()
    with patch.object(type(mechanic), "_install_newest") as install:
        for same_or_behind in ({"version": VERSION}, {"version": "0.0.1"}, {}, {"version": "9;rm -rf"}, {"version": 9}):
            assert await _beat(client, **same_or_behind) == VERSION  # tells the other side
        assert not install.called
        for _ in range(3):
            await _beat(client, version="99.0.0")
            await hass.async_block_till_done(wait_background_tasks=True)
        assert install.call_count == 1  # right away, but not every 5 minutes
        await _beat(client, version="99.0.1")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert install.call_count == 2
    assert not sent(aioclient_mock)


@pytest.mark.parametrize(
    ("body", "installed", "expected"),
    [
        ({"version": "0.0.1"}, None, "linux/update.sh"),
        ({}, None, "linux/update.sh"),
        ({"version": "99.0.0"}, None, "Marketplace"),
        ({"version": "99.0.0"}, "abc", 'Say "restart"'),
        ({"version": "0.0.1", "auto_update": False}, None, None),
    ],
)
async def test_says_so_once_if_sides_stay_different(hass, mechanic, aioclient_mock, hass_client_no_auth, body, installed, expected):
    from custom_components.ai_mechanic.const import VERSION

    client = await hass_client_no_auth()
    mechanic._installed = installed
    with patch.object(type(mechanic), "_install_newest"):
        await _beat(client, **body)
        assert not sent(aioclient_mock)
        if mechanic._out_of_sync_since is not None:
            mechanic._out_of_sync_since -= 8000
        await _beat(client, **body)
        await _beat(client, **body)
    texts = sent(aioclient_mock)
    assert len(texts) == (1 if expected else 0)
    assert not expected or expected in texts[0]
    await _beat(client, version=VERSION)
    assert mechanic._out_of_sync_since is None
    assert VERSION in (await tool(client, "changelog"))[0]


DOCKER = """# My containers
input_text:
  docker_note:  # shown on Resources
    name: "Note"
    max: 100

input_number:
  docker_limit:
    name: Limit
    min: 0
    max: 10

rest:
  - resource: http://admin:hunter2@example.local/x
    password: "geheim123"
    api_token: >-
      multi
      line
"""


@pytest.fixture
async def config(hass, mechanic, tmp_path):
    hass.config.config_dir = str(tmp_path)
    files = {
        "configuration.yaml": "# Mine\nhomeassistant:\n  packages: !include_dir_named packages\n\nscript: !include scripts.yaml\n\ninput_text:\n  ntfy_1:\n    name: Ntfy 1\n    max: 255\n",
        "scripts.yaml": "open_up:\n  alias: Open up\n  sequence:\n    - action: lock.unlock\nhello:\n  alias: Hello\n  sequence:\n    - delay: 1\n",
        "secrets.yaml": "x: topsecret\n",
        "packages/resource_monitor/docker_monitor.yaml": DOCKER.split("rest:")[0],
        "packages/windows/windows_file.yaml": "input_text:\r\n  win:\r\n    max: 10\r\n",
        "packages/private/private_rest.yaml": "rest:" + DOCKER.split("rest:")[1],
        "custom_components/x/services.yaml": "a: 1\n",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_bytes(text.encode())
    (tmp_path / "packages/link.yaml").symlink_to(tmp_path / "secrets.yaml")
    assert await async_setup_component(hass, "input_text", {})
    return tmp_path


FILE = "packages/resource_monitor/docker_monitor.yaml"


async def test_yaml_list_read_and_hide(hass, config, hass_client_no_auth):
    client = await hass_client_no_auth()
    listed = json.loads((await tool(client, "list_yaml"))[0])
    assert listed["packages_folder"] == "packages" and FILE in listed["files"]
    assert not any(x in str(listed) for x in ("secrets", "link", "custom_components"))
    found = json.loads((await tool(client, "list_yaml", search="docker_note"))[0])
    assert found["matches"][0]["file"] == FILE and found["matches"][0]["line"] == 3
    text, _ = await tool(client, "read_yaml", file="packages/private/private_rest.yaml")
    assert not any(x in text for x in ("hunter2", "geheim", "multi", "line")) and "example.local" in text
    for name in ("secrets.yaml", "packages/link.yaml", "../x.yaml", "/etc/passwd", ".storage/auth", "custom_components/x/services.yaml", "packages/../secrets.yaml"):
        assert (await tool(client, "read_yaml", file=name))[1], name
    assert "geheim" not in (await tool(client, "list_yaml", search="geheim"))[0].replace('"geheim"', "")


async def test_yaml_edit_keeps_layout_and_undoes(hass, config, hass_client_no_auth):
    client = await hass_client_no_auth()
    reload = async_mock_service(hass, "input_text", "reload")
    before = (config / FILE).read_text()
    text, failed = await tool(client, "edit_yaml", summary="x", file=FILE, old="    max: 100\n", new="    max: 200\n")
    assert not failed and "active now" in text, text
    assert (config / FILE).read_text() == before.replace("max: 100", "max: 200")  # comments kept
    assert len(reload) == 1
    assert [p.read_text() for p in (config / "ai_mechanic_backups").iterdir()] == [before]
    assert not (await tool(client, "undo"))[1]
    assert (config / FILE).read_text() == before
    # Windows line endings stay
    name = "packages/windows/windows_file.yaml"
    assert not (await tool(client, "edit_yaml", summary="x", file=name, old="  win:\n    max: 10", new="  win:\n    max: 20"))[1]
    assert (config / name).read_bytes() == b"input_text:\r\n  win:\r\n    max: 20\r\n"
    # Edited by hand in between: undo leaves it alone
    (config / name).write_text("input_text: {}\n")
    assert (await tool(client, "undo"))[1]


@pytest.mark.parametrize(
    ("file", "old", "new", "why"),
    [
        (FILE, "max: 100", "max: honderd", "put back"),
        (FILE, "max: 100", "max: [", "valid YAML"),
        (FILE, "    ", "  ", "times"),
        (FILE, "nope", "x", "copy it exactly"),
        (FILE, "", "x", "copy it exactly"),
        (FILE, "input_number:", "shell_command:\n  x: ls\ninput_number:", "off limits"),
        (FILE, "input_number:", "sensor:\n  - platform: command_line\n    command: ls\ninput_number:", "off limits"),
        (FILE, "input_number:", "automation:\n  - actions:\n      - action: lock.unlock\ninput_number:", "off limits"),
        (FILE, "input_number:", "timer: !include /config/secrets.yaml\ninput_number:", "by hand"),
        ("configuration.yaml", "  packages:", "  auth_providers: []\n  packages:", "off limits"),
        ("configuration.yaml", "# Mine", "http:\n  use_x_frame_options: false", "off limits"),
        ("scripts.yaml", "alias: Open up", "alias: Other", "locks or alarms"),
        ("automations.yaml", "a", "b", "update_automation"),
        ("packages/private/private_rest.yaml", "password: <hidden>", "password: x", "hidden"),
    ],
)
async def test_yaml_bad_edits_change_nothing(hass, config, hass_client_no_auth, file, old, new, why):
    client = await hass_client_no_auth()
    before = {p: p.read_bytes() for p in config.rglob("*.yaml") if "backups" not in str(p)}
    text, failed = await tool(client, "edit_yaml", summary="x", file=file, old=old, new=new)
    assert failed and why in text, text
    assert before == {p: p.read_bytes() for p in config.rglob("*.yaml") if "backups" not in str(p)}


async def test_yaml_other_script_next_to_a_lock_is_fine(hass, config, hass_client_no_auth):
    client = await hass_client_no_auth()
    text, failed = await tool(client, "edit_yaml", summary="x", file="scripts.yaml", old="alias: Hello", new="alias: Hi")
    assert not failed, text


async def test_yaml_new_package(hass, config, hass_client_no_auth):
    client = await hass_client_no_auth()
    content = "# Fridge\ninput_number:\n  fridge:\n    min: 0\n    max: 5\n"
    text, failed = await tool(client, "create_yaml", summary="x", file="packages/fridge/fridge.yaml", content=content)
    assert not failed and "restart" in text, text
    assert (config / "packages/fridge/fridge.yaml").read_text() == content
    for name in ("packages/loose.yaml", "packages/a/b/c.yaml", "other/a/b.yaml", "packages/../x/y.yaml", "packages/Up/x.yaml",
                 "packages/x/a-b.yaml", "packages/new/docker_monitor.yaml", FILE, "packages/x/y.txt", "new.yaml"):
        assert (await tool(client, "create_yaml", summary="x", file=name, content=content))[1], name
    assert not (await tool(client, "undo"))[1]
    assert not (config / "packages/fridge").exists()
    text, failed = await tool(client, "create_yaml", summary="x", file="packages/bad/bad.yaml", content="input_number:\n  a: 5\n")
    assert failed and not (config / "packages/bad").exists()


async def test_request_for_missing_ability(hass, mechanic, hass_client_no_auth):
    from custom_components.ai_mechanic.const import VERSION

    client = await hass_client_no_auth()
    assert (await tool(client, "ability_requests"))[0] == "There are none."
    ask = {"goal": "Change the Glances address", "stopped_by": "No tool for it", "needs": "Change the host of an integration"}
    text, failed = await tool(client, "request_ability", details="host: localhost\napi_token: abc123\nhttp://me:pw99@x", **ask)
    assert not failed and all(v in text for v in ask.values())
    assert VERSION in text and "edit_yaml" in text and "localhost" in text
    assert "abc123" not in text and "pw99" not in text
    # Fits in one Telegram message, whatever is filled in
    long = {k: k + "x" * 9000 for k in ("goal", "stopped_by", "needs", "details")}
    assert len((await tool(client, "request_ability", **long))[0]) < 4000
    # The same goal again replaces the old one, and they survive a restart
    await tool(client, "request_ability", **{**ask, "needs": "Something better"})
    await hass.config_entries.async_reload(mechanic.entry.entry_id)
    saved = json.loads((await tool(client, "ability_requests"))[0])
    assert len(saved) == 2 and "Something better" in saved[-1]["text"]
    for n in range(15):
        await tool(client, "request_ability", **{**ask, "goal": f"Goal {n}"})
    assert len(json.loads((await tool(client, "ability_requests"))[0])) == 10
    assert (await tool(client, "request_ability", goal="", stopped_by="", needs=""))[1]


async def test_linux_status_and_update_on_request(hass, mechanic, aioclient_mock, hass_client_no_auth):
    from custom_components.ai_mechanic.const import VERSION

    client = await hass_client_no_auth()

    async def side():
        return json.loads((await tool(client, "changelog"))[0])["claude_side"]

    async def beat(**body):
        r = await client.post("/api/ai_mechanic/heartbeat", json=body, headers={"Authorization": f"Bearer {KEY}"})
        return (await r.json())["update_now"]

    async def ask():
        text, failed = await tool(client, "update_linux")
        for _ in range(20):
            await asyncio.sleep(0)
        return text, failed

    async def message():
        await hass.async_block_till_done(wait_background_tasks=True)
        return sent(aioclient_mock)[-1]

    # Just started: unknown isn't old
    assert "not known yet" in await side()
    assert await beat() is False
    assert await side() == "older than 0.9.0"
    await beat(version="0.9.0")
    assert await side() == "0.9.0"
    # The last version is remembered when this side updates itself
    await hass.config_entries.async_reload(mechanic.entry.entry_id)
    mechanic = hass.data[DOMAIN]
    assert "last known version 0.9.0" in await side()
    with patch("custom_components.ai_mechanic.container_control.READY_WITHIN", 0), patch.object(
        type(mechanic), "_install_newest", return_value="newest"
    ), patch("custom_components.ai_mechanic.mechanic.CATCH_UP_AFTER", 0):
        # Silent for a long time
        mechanic._started -= 5000
        assert "/exit" in await side()
        assert not (await ask())[1]
        assert "can't reach my Linux side" in await message()
        assert await beat(version="0.9.0") is False
        # An older Linux side hears it with its next report
        await ask()
        assert await beat(version="0.9.0") is True
        assert await beat(version="0.9.0") is False
        assert await beat(version=VERSION) is False
        assert await message() == f"✅ My Linux side is on {VERSION} too."
        count = len(sent(aioclient_mock))
        await ask()
        assert await message() == f"✅ Both my halves have the newest version, {VERSION}."
        assert len(sent(aioclient_mock)) == count + 1

        # A newer one hears it at once
        can = {"abilities": ["update_self", "fresh"]}
        await beat(version="0.24.0")
        await _worker(client, **can)

        async def work(kind):
            job = (await _worker(client, wait=True, **can))["job"]
            assert job["kind"] == kind
            await _worker(client, result={"id": job["id"], "ok": True}, **can)

        await ask()
        await work("update_self")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert await beat(version="0.24.0") is False  # not a second time
        assert await beat(version=VERSION) is False
        assert "is on" in await message()
        # Only the chat is behind
        await rpc(client, "tools/list")
        mechanic.stored["chat_tools"] = ["scan"]
        await ask()
        await work("fresh")
        await hass.async_block_till_done(wait_background_tasks=True)
        assert mechanic._fresh_since is not None
        mechanic.stored["updating"] = {"entity_id": "x"}
        assert (await ask())[1]
        mechanic.stored["updating"] = None
    with patch.object(type(mechanic), "_install_newest", return_value="offline"):
        await ask()
        assert any("GitHub can't be reached" in m for m in [await message(), *sent(aioclient_mock)])


async def test_update_everything_continues_in_the_new_code(hass, mechanic, aioclient_mock, _keep_modules):
    async_mock_service(hass, "update", "install")
    aioclient_mock.get(URL, text=COMMIT)
    hass.states.async_set(
        "update.mech", "on",
        {"release_url": "https://github.com/karst/ha-ai-mechanic", "installed_version": "bbbbbbb"},
    )
    mechanic.stored["claude_version"] = "0.1.0"
    await mechanic.async_save()
    assert "Started" in await mechanic.async_update_everything()
    for _ in range(400):
        await asyncio.sleep(0.01)
        new = hass.data.get(DOMAIN)
        if new is not None and new is not mechanic and new._linux_update == "asked":
            break
    assert type(new) is not type(mechanic) and new._linux_update == "asked"
    assert sent(aioclient_mock) == ["⬆️ I updated myself. No restart needed."]
    for task in list(hass._background_tasks):
        if task.get_name() == "ai_mechanic update everything":
            task.cancel()


@pytest.fixture
async def docker(hass, config, socket_enabled):
    """A stand-in for Docker, with secrets in all the usual places."""
    from aiohttp import web

    def item(n, name, **more):
        return {
            "Id": f"{n:064x}", "Names": [f"/{name}"], "Image": f"repo/{name}:1.2", "State": "running",
            "Command": "run --token SECRET", "Labels": {"com.docker.compose.project": "home", "x": "SECRET"},
            "Mounts": [{"Source": "/SECRET"}], "Status": "Up SECRET", **more,
        }

    items = [
        item(1, "glances"), item(2, "ytm-pot"), item(3, "cloudflared"), item(4, "bazarr", State="exited"),
        item(5, "SECRET=x y", Image="repo --password SECRET", Labels={"com.docker.compose.project": "a SECRET"}, State="SECRET"),
    ]
    calls = []

    async def everything(request):
        calls.append((request.method, request.path_qs))
        if request.path == "/containers/json":
            return web.json_response(items)
        n = int(request.path.split("/")[2], 16)
        if n == 3:
            return web.Response(status=500, text="SECRET")
        return web.json_response({
            "RestartCount": 7, "Args": ["SECRET"], "Config": {"Env": ["K=SECRET"], "Cmd": ["SECRET"]},
            "State": {"StartedAt": (dt_util.utcnow() - timedelta(days=3)).isoformat(), "Error": "SECRET",
                      "Health": {"Status": "unhealthy" if n == 2 else "healthy", "Log": [{"Output": "SECRET"}]}},
        })

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", everything)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    (config / FILE).write_text(
        f"monitor_docker:\n  - name: Docker\n    url: tcp://127.0.0.1:{port}\n    containers:\n      - glances\n      - bazarr\n      - ytm-pot-provider\n"
    )
    yield calls
    await runner.cleanup()


async def test_containers_without_secrets(hass, docker, hass_client_no_auth):
    client = await hass_client_no_auth()
    text, failed = await tool(client, "list_containers")
    assert not failed, text
    assert "SECRET" not in text
    data = json.loads(text)
    assert (data["total"], data["running"]) == (5, 3)
    assert data["need_attention"][:1] and set(data["need_attention"]) == {"ytm-pot", "bazarr", "(unusual name)"}
    assert set(data["not_monitored"]) == {"ytm-pot", "cloudflared", "(unusual name)"}
    assert data["in_monitor_docker_but_not_found"] == ["ytm-pot-provider"]
    by_name = {c["name"]: c for c in data["containers"]}
    assert by_name["glances"] == {
        "name": "glances", "project": "home", "image": "repo/glances:1.2", "state": "running",
        "health": "healthy", "restarts": 7, "uptime": "3 days", "monitored": True,
    }
    assert by_name["cloudflared"]["health"] == "unknown"
    allowed = {"name", "project", "image", "state", "health", "restarts", "uptime", "monitored"}
    assert all(set(c) <= allowed for c in data["containers"])
    assert {m for m, _ in docker} == {"GET"}


async def test_containers_when_docker_is_away(hass, config, hass_client_no_auth, socket_enabled):
    client = await hass_client_no_auth()
    for url in ("unix:///nope.sock", "https://x:1", "http://u:SECRET@x:1", "ftp://SECRET"):
        (config / FILE).write_text(f"monitor_docker:\n  - url: {url}\n")
        text, failed = await tool(client, "list_containers")
        assert failed and "SECRET" not in text, text


def test_containers_code_only_reads():
    from pathlib import Path

    code = (Path(__file__).parent.parent / "custom_components/ai_mechanic/containers.py").read_text()
    assert code.count("session.get(") == 2
    assert not any(f"session.{m}" in code for m in ("post", "put", "delete", "request", "ws_connect"))
    assert "_LOGGER" not in code


@pytest.fixture
async def control(hass, config, socket_enabled):
    """A stand-in for Docker whose containers can be controlled."""
    from aiohttp import web

    from custom_components.ai_mechanic import container_control

    boxes = {
        n: {"name": name, "image": image, "project": project, "state": state}
        for n, (name, image, project, state) in enumerate(
            [
                ("homeassistant", "ghcr.io/home-assistant/home-assistant:stable", "10-home", "running"),
                ("ha2", "linuxserver/homeassistant", "10-home", "running"),
                ("matter-server", "ghcr.io/home-assistant-libs/python-matter-server:stable", "20-more", "running"),
                ("cloudflared", "cloudflare/cloudflared:latest", "00-infra", "running"),
                ("jellyfin", "jellyfin/jellyfin", "00-infra", "exited"),
                ("docker-socket-proxy", "tecnativa/docker-socket-proxy", "20-more", "running"),
            ],
            1,
        )
    }
    calls = []

    async def everything(request):
        parts = request.path.split("/")
        if request.path == "/containers/json":
            return web.json_response([
                {"Id": f"{n:064x}", "Names": [f"/{b['name']}"], "Image": b["image"], "State": b["state"],
                 "Labels": {"com.docker.compose.project": b["project"]}}
                for n, b in boxes.items()
            ])
        box = boxes[int(parts[2], 16)]
        if request.method == "POST":
            calls.append((box["name"], parts[3]))
            box["state"] = "exited" if parts[3] == "stop" else "running"
            return web.Response(status=204)
        return web.json_response({"State": {"Status": box["state"]}, "Config": {"Env": ["SECRET"]}})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", everything)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    (config / FILE).write_text(f"monitor_docker:\n  - url: tcp://127.0.0.1:{port}\n")
    with patch.object(container_control, "SETTLE", 0):
        yield calls
    await runner.cleanup()


async def test_control_containers(hass, control, hass_client_no_auth):
    client = await hass_client_no_auth()
    for name, action, result in (
        ("cloudflared", "stop", "exited"), ("cloudflared", "start", "running"),
        ("jellyfin", "start", "running"), ("matter-server", "restart", "running"),
    ):
        text, failed = await tool(client, "control_container", name=name, action=action)
        assert not failed and f"{name} is now {result}" in text and "SECRET" not in text, text
    assert len(control) == 4
    for name, action in (
        ("homeassistant", "stop"), ("homeassistant", "restart"), ("ha2", "stop"), ("docker-socket-proxy", "stop"),
        ("jelly", "stop"), ("", "stop"), ("../x", "stop"), ("jellyfin", "kill"), ("jellyfin", "stop?x=1"), ("jellyfin", "remove"),
    ):
        assert (await tool(client, "control_container", name=name, action=action))[1], (name, action)
    assert len(control) == 4


async def _worker(client, key=KEY, **body):
    r = await client.post("/api/ai_mechanic/heartbeat", json={"worker": True, **body}, headers={"Authorization": f"Bearer {key}"})
    return await r.json() if r.status == 200 else r.status


async def test_update_project(hass, mechanic, control, aioclient_mock, hass_client_no_auth):
    client = await hass_client_no_auth()
    assert (await tool(client, "update_project", project="00-infra"))[1]  # no worker yet
    assert await _worker(client, key="wrong") == 401
    assert await _worker(client) == {"ok": True}
    assert mechanic._last_beat is None  # says nothing about Claude itself
    text, failed = await tool(client, "update_project", project="nope; rm -rf /")
    assert failed and "00-infra, 10-home, 20-more" in text
    assert not (await tool(client, "update_project", project="00-infra"))[1]
    assert (await tool(client, "update_project", project="20-more"))[1]  # one at a time
    job = (await _worker(client))["job"]
    assert job["project"] == "00-infra" and set(job) == {"id", "project", "kind"}
    assert await _worker(client) == {"ok": True}  # handed out once
    await _worker(client, result={"id": "other", "ok": True})
    # Home Assistant restarts in between
    await hass.config_entries.async_reload(mechanic.entry.entry_id)
    await _worker(client, result={"id": job["id"], "ok": True, "changed": ["cloudflared", "bad name SECRET", 5]})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert sent(aioclient_mock) == [
        "✅ 00-infra is updated. Renewed: cloudflared.\n⚠️ Needs attention: jellyfin (exited)."
    ]
    await _worker(client, result={"id": job["id"], "ok": True})
    assert len(sent(aioclient_mock)) == 1
    # A failure only gives a known reason
    for reason, words in (("rate_limit", "Docker Hub"), ("SECRET", "Run it on the server"), (["x"], "Run it")):
        await tool(client, "update_project", project="20-more")
        job = (await _worker(client))["job"]
        with patch("custom_components.ai_mechanic.container_control.REASONS", {**REASONS()}):
            await _worker(client, result={"id": job["id"], "ok": False, "reason": reason if isinstance(reason, str) else "x"})
            await hass.async_block_till_done(wait_background_tasks=True)
        text = sent(aioclient_mock)[-1]
        assert text.startswith("❌ 20-more") and words in text and "SECRET" not in text


def REASONS():
    from custom_components.ai_mechanic.container_control import REASONS as reasons

    return reasons


async def test_update_project_with_home_assistant_needs_backup(hass, mechanic, control, aioclient_mock, hass_client_no_auth):
    client = await hass_client_no_auth()
    await _worker(client)
    await tool(client, "update_project", project="10-home")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "no backup" in sent(aioclient_mock)[-1]
    assert await _worker(client) == {"ok": True}
    backup = async_mock_service(hass, "backup", "create_automatic")
    assert "backup first" in (await tool(client, "update_project", project="10-home"))[0]
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(backup) == 1 and (await _worker(client))["job"]["project"] == "10-home"


async def test_forgotten_jobs_are_reported(hass, mechanic, control, aioclient_mock, hass_client_no_auth):
    client = await hass_client_no_auth()
    for pick_up, words in ((False, "didn't respond"), (True, "never heard")):
        await _worker(client)
        await tool(client, "update_project", project="00-infra")
        if pick_up:
            await _worker(client)
        await mechanic._watch(None)
        mechanic.stored["job"]["at"] -= 4000
        await mechanic._watch(None)
        await mechanic._watch(None)
        assert words in sent(aioclient_mock)[-1]
    assert len(sent(aioclient_mock)) == 2


ALL = ["update", "settings", "change", "undo"]


async def test_compose_settings_and_change(hass, mechanic, control, aioclient_mock, hass_client_no_auth):
    client = await hass_client_no_auth()
    change = {"project": "00-infra", "service": "jellyfin", "setting": "version", "old": "latest", "new": "10.11.4"}
    # A Linux side of 0.14 would run an update for any job, so it never gets another kind
    await _worker(client)
    assert (await tool(client, "compose_settings", project="00-infra"))[1]
    assert (await tool(client, "change_compose", **change))[1]
    await _worker(client, abilities=ALL)

    # Reading: the waiting Linux side gets the question right away
    async def linux_side():
        job = (await _worker(client, abilities=ALL, wait=True))["job"]
        assert (job["kind"], job["project"]) == ("settings", "00-infra")
        await _worker(client, abilities=ALL, result={"id": job["id"], "ok": True, "services": {
            "jellyfin": {"version": "latest", "restart": "always", "memory": "not set", "cpus": "SECRET x",
                         "timezone": 5, "password": "SECRET"}, "bad name SECRET": {}}})

    side = hass.async_create_task(linux_side())
    text, failed = await tool(client, "compose_settings", project="00-infra")
    await side
    assert not failed and "SECRET" not in text
    assert json.loads(text)["jellyfin"] == {
        "version": "latest", "restart": "always", "memory": "not set", "cpus": "(something else)",
        "timezone": "(something else)", "healthcheck": "(something else)",
    }

    # Refused before anything reaches the Linux side
    for wrong in (
        {"setting": "volumes", "new": "/:/x"}, {"setting": "privileged", "new": "true"}, {"new": "1.0 --x"},
        {"new": "x@sha256:1"}, {"new": "evil/image:1"}, {"new": "1\nprivileged: true"}, {"new": "latest"},
        {"setting": "memory", "new": "lots"}, {"setting": "restart", "new": "${X}"}, {"service": "../x"},
        {"project": "nope"}, {"project": "10-home", "service": "homeassistant"},
    ):
        assert (await tool(client, "change_compose", **{**change, **wrong}))[1], wrong
    assert "job" not in await _worker(client, abilities=ALL)

    assert not (await tool(client, "change_compose", **change))[1]
    assert "job" not in await _worker(client)  # still not for 0.14
    job = (await _worker(client, abilities=ALL))["job"]
    assert {k: job[k] for k in ("kind", "service", "setting", "old", "value")} == {
        "kind": "change", "service": "jellyfin", "setting": "version", "old": "latest", "value": "10.11.4"}
    await _worker(client, abilities=ALL, result={"id": job["id"], "ok": True})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "✅ jellyfin: version is now 10.11.4 (was latest)." in sent(aioclient_mock)[-1]
    assert not (await tool(client, "undo"))[1]
    undo = (await _worker(client, abilities=ALL))["job"]
    assert (undo["kind"], undo["change"], undo["service"]) == ("undo", job["id"], "jellyfin")
    await _worker(client, abilities=ALL, result={"id": undo["id"], "ok": False, "reason": "changed_since"})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "changed since" in sent(aioclient_mock)[-1]


async def test_waiting_linux_side_lets_go(hass, mechanic, control, hass_client_no_auth):
    client = await hass_client_no_auth()
    waiting = hass.async_create_task(_worker(client, abilities=ALL, wait=True))
    while mechanic.jobs._worker_seen is None:
        await asyncio.sleep(0)
    await hass.config_entries.async_reload(mechanic.entry.entry_id)
    assert await asyncio.wait_for(waiting, 2) == {"ok": True}


async def test_memory(hass, mechanic, aioclient_mock, hass_client_no_auth):
    client = await hass_client_no_auth()

    async def start(key=KEY):  # what the Linux side asks when Claude starts
        r = await client.post("/api/ai_mechanic/heartbeat", json={"recall": True}, headers={"Authorization": f"Bearer {key}"})
        return r.status, await r.text()

    assert (await start("wrong"))[0] == 401
    assert "You had no note" in (await start())[1]
    assert mechanic._last_beat is None
    text, failed = await tool(client, "save_note", note="Topic: jellyfin\napi_token: abc123")
    assert not failed and "abc123" not in text
    await tool(client, "save_note", note="Topic: 00-infra\nWaiting for: result")
    await tool(client, "scan")  # only looks, so it isn't kept
    await tool(client, "update_project", project="00-infra")
    await tool(client, "edit_yaml", summary="Add x", file="a.yaml", old="password: hunter2", new="y")
    await mechanic.async_tell("✅ 00-infra is updated.\nAll 3 containers are running.")
    # Also after AI Mechanic itself starts again
    await hass.config_entries.async_reload(mechanic.entry.entry_id)
    status, text = await start()
    assert status == 200 and text == (await tool(client, "recall"))[0]
    assert "Topic: 00-infra" in text and "jellyfin" not in text
    assert "You used update_project (project: 00-infra), failed:" in text
    assert "Home Assistant sent the user ✅ 00-infra is updated. / All 3 containers" in text
    assert "hunter2" not in text and "save_note" not in text and "scan (" not in text
    assert text.index("update_project") < text.index("edit_yaml") < text.index("is updated")
    # Automations don't push out the rest, and it stays small enough to load
    mechanic = hass.data[DOMAIN]
    for n in range(15):
        await mechanic.async_automation_message(f"window {n}")
    text = mechanic.recall()
    assert text.count("An automation sent") == 3 and "window 14" in text and "update_project" in text
    await tool(client, "save_note", note="n" * 1500)
    for _ in range(40):
        await mechanic.async_tell("m" * 3000)
    assert len(mechanic.recall()) < 9500
    assert (await tool(client, "save_note", note="n" * 1501))[1] and (await tool(client, "save_note", note=" "))[1]


async def test_notifications(hass, mechanic, hass_client_no_auth):
    from homeassistant.components import persistent_notification as pn

    client = await hass_client_no_auth()
    assert json.loads((await tool(client, "read_notifications"))[0]) == {"count": 0, "notifications": []}
    # The way hOn writes them: one long notification for every program
    for i in range(30):
        name = "iot_wash_dark" if i == 7 else f"program_{i}"
        extra = "permanentPressStatus: ['0', '1'] - Default: 0\n" if i == 7 else ""
        text = "#### Parameters:\n" + "".join(f"option{n}: \t\t[0 - 5] - Default: 1 - Step: 1\n" for n in range(40))
        pn.async_create(hass, f"{text}{extra}nightWashStatus: ['0', '1']\napi_token: abc123", f"Program [{name}]")
    pn.async_create(hass, "Login attempt from 1.2.3.4", "Login attempt failed", "http-login")
    data = json.loads((await tool(client, "read_notifications"))[0])
    assert data["count"] == 31 and len(data["titles"]) == 31 and "note" in data
    text, _ = await tool(client, "read_notifications", title="iot_wash_dark")
    assert "permanentPressStatus" in text and "option39" in text and "abc123" not in text
    text, _ = await tool(client, "read_notifications", title="iot_wash_dark", search="PRESS")
    found = json.loads(text)["notifications"][0]["text"]
    assert "permanentPressStatus" in found and len(found.splitlines()) == 3
    assert json.loads((await tool(client, "read_notifications", search="permanentpress"))[0])["count"] == 1
    assert json.loads((await tool(client, "read_notifications", search="abc123"))[0])["count"] == 0

    # The daily report mentions them in one line, and not again
    report = await mechanic.async_report()
    assert "🔐" in report and "30 notifications are waiting" in report and len(report.splitlines()) == 3
    assert await mechanic.async_report() is None

    for wrong in ({"title": "Program", "count": 29}, {"title": "Pr", "count": 30}, {"title": "", "count": 31},
                  {"title": "Login", "count": 1}, {"title": "http-login", "count": 1}, {"title": "nope", "count": 0}):
        assert (await tool(client, "dismiss_notifications", **wrong))[1], wrong
    assert json.loads((await tool(client, "read_notifications"))[0])["count"] == 31
    assert (await tool(client, "dismiss_notifications", title="Program [", count=30)) == ("Dismissed 30.", False)
    assert json.loads((await tool(client, "read_notifications"))[0])["notifications"][0]["id"] == "http-login"


async def test_own_and_ignored_notifications_stay_out_of_the_report(hass, mechanic):
    from homeassistant.components import persistent_notification as pn

    pn.async_create(hass, "x", "AI Mechanic")
    assert await mechanic.async_scan_now() == []
    pn.async_create(hass, "x", "Something new")
    assert [p.title for p in await mechanic.async_scan_now()] == ['There is a notification: "Something new".']
    await mechanic.async_ignore("notifications", "Something")
    assert mechanic.problems == []


async def test_new_device_in_daily_report_is_remembered(hass, mechanic):
    flows = []

    def _flows(*_args, **_kwargs):
        return flows

    def _found(name):
        return {
            "handler": "shelly",
            "context": {"source": "zeroconf", "unique_id": name, "title_placeholders": {"name": name}},
        }

    with patch.object(hass.config_entries.flow, "async_progress", _flows):
        assert await mechanic.async_report() is None
        flows.append(_found("Plug"))
        assert (await mechanic.async_report()).startswith("📡 New device found: Plug (Shelly).")
        assert await hass.config_entries.async_reload(mechanic.entry.entry_id)
        await hass.async_block_till_done()
        again = hass.data[DOMAIN]
        assert again is not mechanic
        assert await again.async_report() is None
        flows.append(_found("Lamp"))
        assert "Lamp (Shelly)" in await again.async_report()


async def test_diagnose_bluetooth(hass, mechanic, hass_client_no_auth):
    client = await hass_client_no_auth()
    entry = MockConfigEntry(domain="bluetooth", title="UB500 (0C:EF:15:5D:96:80)", unique_id="0C:EF:15:5D:96:80")
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_RETRY, "address 0C:EF:15:5D:96:80 not found")
    # Without the Linux side, there is still Home Assistant's own view
    data = json.loads((await tool(client, "diagnose_bluetooth"))[0])
    assert "update the Linux side" in data["machine_not_read"]
    assert data["home_assistant"]["configured"] == [{
        "title": "UB500 ((address …96:80))", "state": "setup_retry", "reason": "address (address …96:80) not found"}]
    assert "net_admin" in data["home_assistant"]["container"]

    abilities = [*ALL, "bluetooth"]

    async def linux_side():
        job = (await _worker(client, abilities=abilities, wait=True))["job"]
        assert job["kind"] == "bluetooth" and set(job) == {"id", "kind"}
        await _worker(client, abilities=abilities, result={
            "id": job["id"], "ok": True, "secret": "SECRET", "system": {"kernel": "6.8", "hostname": "SECRET"},
            "adapters": [{"name": "hci0", "powered": "off", "serial": "SECRET"}, "SECRET"], "usb": "SECRET",
            "log": [{"text": "hci0 AA:BB:CC:DD:EE:FF api_key failed\u202e", "times": 2}] * 99,
            "modules": ["btusb"], "log_readable": "SECRET",
        })

    hass.config.components.add("bluetooth")

    class Manager:
        async def async_get_bluetooth_adapters(self, cached):
            return {"hci1": {"address": "AA:BB:CC:DD:EE:01", "manufacturer": "Intel", "powered": False}}

    api = SimpleNamespace(
        _get_manager=lambda _hass: Manager(),
        async_current_scanners=lambda _hass: [SimpleNamespace(name="hci1 (AA:BB:CC:DD:EE:01)", scanning=False)])
    await _worker(client, abilities=abilities)
    side = hass.async_create_task(linux_side())
    with patch.dict(sys.modules, {"homeassistant.components.bluetooth.api": api}):
        text, failed = await tool(client, "diagnose_bluetooth")
    await side
    assert not failed and "SECRET" not in text and "AA:BB" not in text and "0C:EF" not in text
    data = json.loads(text)
    assert data["machine"]["adapters"] == [{"name": "hci0", "powered": "off"}, {}]
    assert len(data["machine"]["log"]) == 40 and data["machine"]["log_readable"] is False
    assert data["home_assistant"]["adapters"][0]["address"] == "(address …EE:01)"
    assert data["home_assistant"]["scanners"][0]["scanning"] is False


async def test_create_dashboard(hass, boards, hass_client_no_auth):
    from homeassistant.components.lovelace.const import LOVELACE_DATA

    client = await hass_client_no_auth()
    mechanic = hass.data[DOMAIN]
    before = set(hass.data[LOVELACE_DATA].dashboards)
    text, failed = await tool(client, "create_dashboard", title=" Cleanup  day ", icon="mdi:broom")
    assert not failed, text
    made = json.loads(text)
    assert (made["dashboard"], made["view"]) == ("dashboard-cleanup-day", 1)
    board = hass.data[LOVELACE_DATA].dashboards["dashboard-cleanup-day"]
    assert board.config["title"] == "Cleanup day" and board.config["icon"] == "mdi:broom"
    assert "dashboard-cleanup-day" in hass.data["frontend_panels"]
    listed = json.loads((await tool(client, "list_dashboards"))[0])
    assert {"dashboard": "dashboard-cleanup-day", "title": "Cleanup day",
            "views": [{"view": 1, "title": "Cleanup day"}]} in listed
    for wrong in ({"title": "cleanup DAY"}, {"title": " "}, {"title": "!!"}, {"title": "x", "icon": "<svg>"}):
        assert (await tool(client, "create_dashboard", **wrong))[1], wrong
    assert set(hass.data[LOVELACE_DATA].dashboards) == before | {"dashboard-cleanup-day"}

    # Empty: undo takes only the new one away. The same name can be used again
    assert not (await tool(client, "undo"))[1]
    assert set(hass.data[LOVELACE_DATA].dashboards) == before
    assert (await boards["my-phone"].async_load(False))["views"][0]["title"] == "Home"
    assert not (await tool(client, "create_dashboard", title="Cleanup day"))[1]
    saved = mechanic.stored["undo"]

    # A card goes on it, and after that it isn't thrown away
    await tool(client, "try_card", title="Clean", card={"type": "markdown", "content": "Hi"})
    text, failed = await tool(client, "publish_card", summary="x", number=1, dashboard="dashboard-cleanup-day", view=1)
    assert not failed, text
    mechanic.stored["undo"] = saved
    text, failed = await tool(client, "undo")
    assert failed and "isn't empty" in text
    # Another address if that one is taken by something else
    hass.data["frontend_panels"]["dashboard-kitchen"] = hass.data["frontend_panels"]["dashboard-cleanup-day"]
    assert json.loads((await tool(client, "create_dashboard", title="Kitchen"))[0])["dashboard"] == "dashboard-kitchen-2"


async def test_fresh_chat(hass, mechanic, aioclient_mock, hass_client_no_auth):
    from custom_components.ai_mechanic import mcp

    client = await hass_client_no_auth()
    head = {"Authorization": f"Bearer {KEY}"}

    async def beat():
        return await (await client.post("/api/ai_mechanic/heartbeat", json={"version": "0.24.0"}, headers=head)).json()

    async def start():
        return await (await client.post("/api/ai_mechanic/heartbeat", json={"recall": True}, headers=head)).text()

    ask = {"goal": "x", "stopped": "y", "need": "z"}
    assert (await beat())["new_tools"] is False  # nothing known about the chat yet
    await rpc(client, "tools/list")
    assert (await beat())["new_tools"] is False
    with patch.object(mcp, "TOOL_NAMES", [*mcp.TOOL_NAMES, "brand_new"]):
        # Also after the update that brought the tool
        await hass.config_entries.async_reload(mechanic.entry.entry_id)
        assert (await beat())["new_tools"] is True
        text, failed = await tool(client, "request_ability", **ask)
        assert failed and "brand_new" in text and "fresh_chat" in text
        await rpc(client, "tools/list")
        assert (await beat())["new_tools"] is False
    mechanic = hass.data[DOMAIN]
    assert "brand_new" not in (await tool(client, "request_ability", **ask))[0]

    assert (await tool(client, "fresh_chat"))[1]  # the Linux side isn't ready
    await _worker(client, abilities=["fresh"])

    async def linux_side():
        job = (await _worker(client, abilities=["fresh"], wait=True))["job"]
        assert job["kind"] == "fresh"
        await _worker(client, abilities=["fresh"], result={"id": job["id"], "ok": True})

    for back in (True, False):
        side = hass.async_create_task(linux_side())
        text, failed = await tool(client, "fresh_chat")
        await side
        assert not failed and "after your answer" in text
        count = len(sent(aioclient_mock))
        await mechanic._watch(None)
        assert len(sent(aioclient_mock)) == count
        if back:
            assert "What you knew before" in await start()
            await hass.async_block_till_done(wait_background_tasks=True)
            assert "started fresh" in sent(aioclient_mock)[-1]
            await start()  # a later start says nothing
        else:
            mechanic._fresh_since -= 1000
            await mechanic._watch(None)
            assert "couldn't start a fresh chat" in sent(aioclient_mock)[-1]
        await mechanic._watch(None)
        await hass.async_block_till_done(wait_background_tasks=True)
        assert len(sent(aioclient_mock)) == count + 1


async def test_ignore_only_while_a_condition_holds(hass, mechanic, freezer, aioclient_mock, hass_client_no_auth):
    client = await hass_client_no_auth()
    entry = await _broken(hass, [True])
    devices, entities = dr.async_get(hass), er.async_get(hass)
    lights = {}
    for i, name in enumerate(("Front studio light", "Back left studio light", "Back right studio light", "Hue dimmer switch 1")):
        device = devices.async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("demo_x", str(i))}, name=name)
        lights[name] = entities.async_get_or_create(
            "switch", "demo_x", str(i), config_entry=entry, device_id=device.id).entity_id
        hass.states.async_set(lights[name], "unavailable")
    rocker = "light.rocker"
    hass.states.async_set(rocker, "off", {"friendly_name": "Rocker"})
    freezer.tick(4000)
    assert "4 Hue devices are offline" in await mechanic.async_report()

    rule = {"what": "device_offline", "text": "studio light", "while_entity": rocker, "while_state": "off"}
    text, failed = await tool(client, "ignore", **rule)
    assert not failed and "only while Rocker is off (now off)" in text
    # Only the dimmer is left, and the rest isn't called solved
    text = await mechanic.async_report()
    assert text == "1 thing today\n1. 🔌 Hue dimmer switch 1 is offline. Check its power or battery."
    assert await mechanic.async_report() is None

    # On: the lights get a moment to come back. After that, it's a real fault
    hass.states.async_set(rocker, "on", {"friendly_name": "Rocker"})
    assert len(await mechanic.async_scan_now()) == 1
    freezer.tick(700)
    assert [p.title for p in await mechanic.async_scan_now()] == ["4 Hue devices are offline."]
    assert "(now on)" in (await tool(client, "ignored"))[0]
    # Off again, or the lights work: nothing to say about them
    hass.states.async_set(rocker, "off", {"friendly_name": "Rocker"})
    assert len(await mechanic.async_scan_now()) == 1
    await hass.config_entries.async_reload(mechanic.entry.entry_id)
    mechanic = hass.data[DOMAIN]
    assert "studio light" in (await tool(client, "ignored"))[0]
    for state in ("unavailable", None):  # then it can't be known, so it is reported
        hass.states.async_set(rocker, state) if state else hass.states.async_remove(rocker)
        assert [p.kind for p in await mechanic.async_scan_now()] == ["devices_offline"]
    assert "no longer exists" in (await tool(client, "ignored"))[0]

    for change in ({"while_entity": "light.nope"}, {"while_state": ""}, {"while_entity": ""}):
        assert (await tool(client, "ignore", **{**rule, **change}))[1], change
    assert not (await tool(client, "ignore", what="battery", text="remote"))[1]
    hass.states.async_set(rocker, "off")
    text, failed = await tool(client, "ignore", **{**rule, "what": "battery", "text": "remote"})
    assert failed and "number 2" in text
    assert "Reported again: device_offline" in (await tool(client, "unignore", number=1))[0]


async def test_group_that_is_really_solved(hass, mechanic, freezer):
    entry = await _broken(hass, [True])
    ids = []
    for i in range(4):
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("demo_x", str(i))}, name=f"Plug {i}")
        ids.append(er.async_get(hass).async_get_or_create(
            "switch", "demo_x", str(i), config_entry=entry, device_id=device.id).entity_id)
        hass.states.async_set(ids[-1], "unavailable")
    freezer.tick(4000)
    assert "4 Hue devices" in await mechanic.async_report()
    for entity_id in ids:
        hass.states.async_set(entity_id, "on")
    assert await mechanic.async_report() == "✅ Solved: 4 Hue devices are offline."


async def test_linux_side_that_does_not_update(hass, mechanic, aioclient_mock):
    mechanic.stored["claude_version"] = "0.23.0"
    mechanic._last_beat = 1e12
    with patch("custom_components.ai_mechanic.container_control.READY_WITHIN", 0):
        await mechanic.async_update_rest(True)
    await mechanic._watch(None)
    assert not sent(aioclient_mock)
    mechanic._linux_asked -= 1000
    await mechanic._watch(None)
    await mechanic._watch(None)
    assert len(sent(aioclient_mock)) == 1 and "still on 0.23.0" in sent(aioclient_mock)[0]


async def test_newer_images(hass, mechanic, docker, aioclient_mock, hass_client_no_auth):
    client = await hass_client_no_auth()
    can = {"abilities": ["image_updates"]}

    def image(n, name, status="newer", newest="a" * 16, project="home", **more):
        return {"id": f"{n:064x}", "name": name, "project": project, "status": status, "newest": newest, **more}

    images = [
        image(0x1 << 220, "glances"), image(2, "ytm-pot", "current", fixed=True), image(3, "db", project=""),
        image(4, "mine", "unknown", "", reason="private"), image(5, "pin", "pinned", ""), image(6, "own", "local", ""),
        image(7, "zig", project="04-media"), image(8, "SECRET x", env="SECRET"), "SECRET",
        image(9, "odd", "SECRET", "SECRET", reason="SECRET", extra="SECRET"),
    ]

    async def answer():
        job = (await _worker(client, wait=True, **can))["job"]
        assert job["kind"] == "image_updates"
        await _worker(client, result={"id": job["id"], "ok": True, "images": images}, **can)

    async def report():
        await _worker(client, **can)
        side = hass.async_create_task(answer())
        text = await mechanic.async_report()
        await side
        return text

    assert await mechanic.async_report() is None  # no Linux side: nothing to tell
    assert "not yet" in json.loads((await tool(client, "list_containers"))[0])["newer_images_looked_up"]
    assert await report() == (
        "🐳 3 containers can be updated:\n• 04-media: zig\n• home: glances\n• without a project: db\n"
        'Say for example "update 04-media".')
    assert await report() is None  # the same ones aren't repeated
    # One is newer again, one is updated, and one can't be reached today
    images[0]["newest"], images[2]["status"], images[6]["status"] = "b" * 16, "current", "unknown"
    assert (await report()).startswith("🐳 1 container can be updated:\n• home: glances")
    images[6]["status"] = "newer"
    assert await report() is None

    side = hass.async_create_task(answer())
    text, failed = await tool(client, "container_updates")
    await side
    assert not failed and "SECRET" not in text
    found = json.loads(text)
    assert found["newer_image"] == {"04-media": ["zig"], "home": ["glances"]}
    assert found["stays_on_its_version"] == ["ytm-pot", "pin"] and found["built_on_the_server"] == ["own"]
    assert found["could_not_check"]["mine"].startswith("the registry wants a login")
    # Something the user doesn't want to hear about
    assert not (await tool(client, "ignore", what="container_update", text="04-media"))[1]
    images[6]["newest"] = "c" * 16
    assert await report() is None

    # In the overview, by container, so a renewed one isn't called old
    images[0]["id"] = f"{1:064x}"
    images[0]["newest"] = "d" * 16
    images[1].update(status="newer", id="f" * 64)
    await report()
    overview = json.loads((await tool(client, "list_containers"))[0])
    assert overview["newer_images_looked_up"][:2] == "20" and not any("id" in c for c in overview["containers"])


def test_newer_is_matched_by_container():
    from custom_components.ai_mechanic import image_updates

    items = [{"id": "a", "status": "newer"}, {"id": "b", "status": "current"}]
    assert image_updates.newer_ids(SimpleNamespace(stored={"images": {"at": "x", "items": items}})) == ("x", {"a"})
    assert image_updates.newer_ids(SimpleNamespace(stored={"images": None})) == ("", set())
