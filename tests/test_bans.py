"""Tests for lifting a login ban."""

from ipaddress import ip_address
import json
from types import SimpleNamespace as NS

import pytest
import yaml

from custom_components.ai_mechanic import bans
from custom_components.ai_mechanic.fixes import FixError
from homeassistant.components.http.ban import KEY_BAN_MANAGER, KEY_FAILED_LOGIN_ATTEMPTS, IpBanManager

from .test_mechanic import mechanic, tool  # noqa: F401

FILE = """# my own note
203.0.113.7:
  banned_at: '2026-12-29T20:00:00+00:00'

192.168.178.20:
  banned_at: '2026-12-30T08:00:00+00:00'

'2001:db8::1':
  banned_at: '2026-12-28T08:00:00+00:00'

127.0.0.1:
  banned_at: '2026-12-01T08:00:00+00:00'
"""


@pytest.fixture
async def manager(hass, mechanic, hass_client_no_auth, tmp_path):  # noqa: F811
    """Home Assistant's own list of bans, with a file."""
    client = await hass_client_no_auth()
    found = hass.http.app[KEY_BAN_MANAGER]
    path = tmp_path / "ip_bans.yaml"
    path.write_text(FILE)
    found.path = str(path)
    await found.async_load()
    return NS(client=client, path=path, real=found)


async def test_list(hass, manager):
    hass.data["dhcp"] = NS(address_data={"aabb": {"ip": "192.168.178.20", "hostname": "phone<b>"}})
    found = bans.list_bans(hass)
    assert found["total"] == 4
    assert [b["address"] for b in found["banned"]] == ["192.168.178.20", "203.0.113.7", "2001:db8::1", "127.0.0.1"]
    assert found["banned"][0]["calls_itself"] == "phone b" and "home network" in found["banned"][0]["from"]
    assert found["banned"][3]["from"].startswith("this server itself")
    assert "2026-12-30T" in found["banned"][0]["banned_at"]


async def test_lift_works_right_away(hass, manager):
    # This test itself comes from 127.0.0.1, so it is really locked out
    assert (await manager.client.get("/manifest.json")).status == 403
    hass.http.app[KEY_FAILED_LOGIN_ATTEMPTS][ip_address("127.0.0.1")] = 9
    text = await bans.async_lift(hass, " 127.0.0.1 ")
    assert "without a restart" in text and "Still banned: 3" in text
    assert (await manager.client.get("/manifest.json")).status != 403
    assert ip_address("127.0.0.1") not in hass.http.app[KEY_FAILED_LOGIN_ATTEMPTS]
    # The rest of the file is untouched, and it stays that way after a restart
    assert manager.path.read_text() == FILE[: FILE.index("127.0.0.1")]
    again = IpBanManager(hass)
    again.path = str(manager.path)
    await again.async_load()
    assert len(again.ip_bans_lookup) == 3
    text, failed = await tool(manager.client, "lift_ban", address="2001:0db8:0:0::1")
    assert not failed, text
    assert set(yaml.safe_load(manager.path.read_text())) == {"203.0.113.7", "192.168.178.20"}
    assert "# my own note" in manager.path.read_text()
    assert json.loads((await tool(manager.client, "banned_addresses"))[0])["total"] == 2
    # Home Assistant can still add one afterwards
    await manager.real.async_add_ban(ip_address("198.51.100.1"))
    assert len(yaml.safe_load(manager.path.read_text())) == 3


async def test_refused(hass, manager):
    for wrong in ("", "all", "*", "192.168.178.0/24", "203.0.113.7, 127.0.0.1", "203.0.113", "8.8.8.8"):
        with pytest.raises(FixError):
            await bans.async_lift(hass, wrong)
    for text in ("{203.0.113.7: {banned_at: null}, 1.1.1.1: {banned_at: null}}", "not: [valid", "- a\n- b\n"):
        manager.path.write_text(text)
        with pytest.raises(FixError, match="couldn't be changed safely"):
            await bans.async_lift(hass, "203.0.113.7")
        assert manager.path.read_text() == text
    assert len(manager.real.ip_bans_lookup) == 4


async def test_last_one_and_no_file(hass, manager):
    manager.path.write_text("\n203.0.113.7:\n  banned_at: null\n")
    await bans.async_lift(hass, "203.0.113.7")
    assert yaml.safe_load(manager.path.read_text()) is None
    manager.path.unlink()
    await bans.async_lift(hass, "192.168.178.20")
    assert not manager.path.exists() and len(manager.real.ip_bans_lookup) == 2


async def test_banning_is_off():
    with pytest.raises(FixError, match="turned off"):
        bans.list_bans(NS(http=NS(app={})))
