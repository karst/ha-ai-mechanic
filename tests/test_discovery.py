"""Tests for finding devices that aren't added yet."""

import json
import sys
from types import SimpleNamespace as NS
from unittest.mock import patch

from pytest_homeassistant_custom_component.common import MockConfigEntry
from zeroconf import DNSCache, current_time_millis
from zeroconf.asyncio import AsyncServiceInfo

from custom_components.ai_mechanic.discovery import async_find_devices, async_new_devices
from homeassistant.helpers import device_registry as dr


def _dhcp(hass, **devices):
    hass.data["dhcp"] = NS(address_data={
        mac: {"hostname": name, "ip": ip} for mac, (name, ip) in devices.items()
    })


async def test_nothing_running(hass):
    found = await async_find_devices(hass, {})
    assert found["on_the_network"] == [] and found["waiting_in_home_assistant"] == []
    assert found["could_not_check"] == ["network (DHCP)", "mDNS", "SSDP", "Bluetooth"]


async def test_only_what_is_not_set_up(hass):
    entry = MockConfigEntry(domain="hue", data={"host": "192.168.1.2", "api_key": "SECRET", "nested": {"password": "SECRET"}})
    entry.add_to_hass(hass)
    MockConfigEntry(domain="cast", source="ignore", unique_id="aa:bb:cc:00:00:03").add_to_hass(hass)
    MockConfigEntry(domain="esphome", data={"host": "bed.local"}).add_to_hass(hass)
    dr.async_get(hass).async_get_or_create(config_entry_id=entry.entry_id, connections={("mac", "aa:bb:cc:00:00:01")})
    _dhcp(
        hass,
        aabbcc000001=("known-by-mac", "192.168.1.1"), aabbcc000002=("known-by-ip", "192.168.1.2"),
        aabbcc000003=("ignored", "192.168.1.3"), aabbcc000004=("bed", "192.168.1.4"),
        fc0fe7000005=("neo-12", "192.168.1.5"), aabbcc000006=("roomzilla<b>\n", "192.168.1.6"),
        aabbcc000007=("whatever", "127.0.0.1"),
    )
    repository = lambda **data: NS(data=NS(**{  # noqa: E731
        "category": "integration", "archived": False, "domain": None, "manifest_name": None, "topics": [],
        "full_name": "a/b", "installed": False, "stargazers_count": 1, **data}))
    market = MockConfigEntry(domain="marketplace")
    market.add_to_hass(hass)
    market.runtime_data = NS(repositories=NS(list_all=[
        repository(domain="roomzilla", manifest_name="Roomzilla Vacuum", full_name="x/roomzilla"),
        repository(domain="other"), repository(domain="roomzilla", category="theme"),
        repository(domain="roomzilla", archived=True),
    ]))
    found = await async_find_devices(hass, {})
    text = json.dumps(found)
    assert [d["ip"] for d in found["on_the_network"]] == ["192.168.1.5", "192.168.1.6"]
    assert found["on_the_network"][0]["integrations"] == [{"integration": "actron_air", "used_already": False}]
    assert found["on_the_network"][1]["name"] == "roomzilla b"
    assert found["on_the_network"][1]["maybe_in_marketplace"] == [
        {"name": "Roomzilla Vacuum", "repository": "x/roomzilla", "installed": False}]
    assert "SECRET" not in text and "aabbcc" not in text and "fc0fe7" not in text  # no MAC addresses either


async def test_mdns_and_ssdp_are_put_together(hass):
    kind = "_googlecast._tcp.local."
    info = AsyncServiceInfo(kind, f"TV-1.{kind}", 8009, addresses=[bytes([192, 168, 1, 9])], server="tv.local.",
                            properties={"md": "Chromecast", "fn": "TV", "cd": "SECRET"})
    cache = DNSCache()
    cache.async_add_records([info.dns_pointer(), info.dns_service(), info.dns_text(), *info.dns_addresses()])
    hass.data["zeroconf"] = NS(zeroconf=NS(cache=cache))
    hass.data["zeroconf_discovery"] = NS(zeroconf_types=[kind])
    removed = []

    class Scanner:
        async def async_register_callback(self, job, _match):
            for location in ("http://192.168.1.9:80/x", None):
                job.target(NS(ssdp_location=location, ssdp_st="x", ssdp_nt=None,
                              upnp={"friendlyName": "TV", "manufacturer": "Google", "serialNumber": "SECRET"}), None)
            return lambda: removed.append(1)

    hass.data["ssdp"] = {"scanner": Scanner()}
    assert info.load_from_cache(NS(cache=cache), current_time_millis())
    found = await async_find_devices(hass, {})
    [device] = found["on_the_network"]
    assert device["seen_by"] == ["SSDP", "mDNS"] and device["services"] == ["_googlecast"]
    assert device["integrations"] == [{"integration": "cast", "used_already": False}]
    assert device["manufacturer"] == "Chromecast TV / Google" and removed == [1]
    assert "SECRET" not in json.dumps(found) and found["could_not_check"] == ["network (DHCP)", "Bluetooth"]


async def test_bluetooth(hass):
    entry = MockConfigEntry(domain="switchbot", unique_id="aabbcc000001")
    entry.add_to_hass(hass)
    see = lambda n, name, rssi: NS(address=f"AA:BB:CC:00:00:0{n}", name=name, rssi=rssi, manufacturer="Acme")  # noqa: E731
    seen = [see(1, "known", -50), see(2, "Thing", -90), see(3, "GVH5075", -60), see(4, "AA:BB:CC:00:00:04", -40), see(5, "Near", -30)]
    hass.config.components.add("bluetooth")
    with patch.dict(sys.modules, {
        "homeassistant.components.bluetooth": NS(async_discovered_service_info=lambda _hass, _all: seen),
        "homeassistant.components.bluetooth.match": NS(
            ble_device_matches=lambda m, i: m["domain"] == "govee_ble" and i.name.startswith("GVH")),
    }):
        found = await async_find_devices(hass, {})
    assert [d["name"] for d in found["bluetooth"]] == ["GVH5075", "Near", "Thing"]
    assert found["bluetooth"][0]["integrations"][0]["integration"] == "govee_ble"
    assert found["bluetooth_without_name"] == 1 and "00:0" not in json.dumps(found)


async def test_waiting_discoveries(hass):
    flows = [
        {"handler": "shelly", "context": {"source": "zeroconf", "title_placeholders": {"name": "Plug", "code": "SECRET"}}},
        {"handler": "tuya", "context": {"source": "reauth"}}, {"handler": "x", "context": {"source": "dhcp"}},
    ]
    with patch.object(hass.config_entries.flow, "async_progress", return_value=flows):
        found = await async_find_devices(hass, {})
    assert found["waiting_in_home_assistant"] == [
        {"name": "Plug", "integration": "shelly", "found_by": "zeroconf"},
        {"name": "x", "integration": "x", "found_by": "dhcp"},
    ]


async def test_one_broken_source_does_not_stop_the_rest(hass):
    _dhcp(hass, aabbcc000006=("vacuum", "192.168.1.6"))
    hass.data["ssdp"] = {"scanner": None}
    found = await async_find_devices(hass, {})
    assert found["network_total"] == 1 and "SSDP" in found["could_not_check"]


def _flow(domain, name, **context):
    return {"handler": domain, "context": {"source": "zeroconf", "title_placeholders": {"name": name}, **context}}


async def test_daily_line_mentions_each_device_once(hass):
    told = {}
    flows = [_flow("shelly", "Plug", unique_id="A1")]
    with patch.object(hass.config_entries.flow, "async_progress", side_effect=lambda: flows):
        assert await async_new_devices(hass, told) == (
            "📡 1 device can be added to Home Assistant. Ask me which.")
        assert await async_new_devices(hass, told) is None
        flows[0] = _flow("shelly", "Renamed", unique_id="a1")
        assert await async_new_devices(hass, told) is None
        flows.append(_flow("shelly", "Plug 2", unique_id="A2"))
        assert await async_new_devices(hass, told) == (
            "📡 New device found: Plug 2 (Shelly). You can add it under Settings > Devices & services.")
        kept = flows.copy()
        flows.clear()  # gone for a while, for example after a restart
        assert await async_new_devices(hass, told) is None
        flows.extend(kept)
        assert await async_new_devices(hass, told) is None
        flows.extend([_flow("cast", "Google Cast"), _flow("not_there", "X"), _flow("hue", "B"), _flow("hue", "C")])
        assert await async_new_devices(hass, told) == (
            "📡 New devices found: Google Cast, X (not_there), B (Philips Hue), 1 more. "
            "You can add them under Settings > Devices & services.")
    assert "A1" not in json.dumps(told)


async def test_first_time_without_devices_then_one(hass):
    told = {}
    assert await async_new_devices(hass, told) is None
    with patch.object(hass.config_entries.flow, "async_progress", return_value=[_flow("shelly", "Plug")]):
        assert "New device found: Plug" in await async_new_devices(hass, told)


async def test_list_marks_what_is_new_and_the_daily_update_knows(hass):
    told = {}
    _dhcp(hass, aabbcc000006=("vacuum", "192.168.1.6"))
    found = await async_find_devices(hass, told)
    assert "new" not in found["on_the_network"][0] and "keys" not in json.dumps(found)
    _dhcp(hass, aabbcc000006=("vacuum", "192.168.1.77"), aabbcc000007=("vacuum", "192.168.1.6"))
    with patch.object(hass.config_entries.flow, "async_progress", return_value=[_flow("shelly", "Plug")]):
        found = await async_find_devices(hass, told)
        assert {d["ip"]: d.get("new") for d in found["on_the_network"]} == {"192.168.1.77": None, "192.168.1.6": True}
        assert found["waiting_in_home_assistant"][0]["new"] is True
        assert await async_new_devices(hass, told) is None
        found = await async_find_devices(hass, told)
        assert '"new"' not in json.dumps(found)


async def test_memory_stays_small_and_keeps_the_newest(hass):
    told = {"waiting": [str(n) for n in range(1000)]}
    with patch.object(hass.config_entries.flow, "async_progress", return_value=[_flow("shelly", "Plug")]):
        assert await async_new_devices(hass, told)
        assert await async_new_devices(hass, told) is None
    assert len(told["waiting"]) == 1000 and "0" not in told["waiting"] and "999" in told["waiting"]
