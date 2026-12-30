"""See which addresses Home Assistant has banned, and lift one ban.

A ban is in memory and in ip_bans.yaml, so both are changed and no restart is
needed. This never adds a ban, and never lifts more than one at a time.
"""

from __future__ import annotations

from ipaddress import IPv4Address, IPv6Address, ip_address
from pathlib import Path
from typing import Any

import yaml

from homeassistant.components.http.ban import KEY_BAN_MANAGER, KEY_FAILED_LOGIN_ATTEMPTS
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.file import write_utf8_file_atomic

from .discovery import _clean
from .fixes import FixError

type Address = IPv4Address | IPv6Address
SHOWN = 50


def _manager(hass: HomeAssistant) -> Any:
    manager = hass.http.app.get(KEY_BAN_MANAGER)
    if manager is None:
        raise FixError("Home Assistant doesn't ban addresses, because that is turned off.")
    return manager


def _parse(text: str) -> Address:
    try:
        return ip_address(text.strip())
    except ValueError:
        raise FixError("Give one full IP address, as shown by banned_addresses.") from None


def _where(address: Address) -> str:
    """Say where an address is, because that decides what a ban blocks."""
    real = getattr(address, "ipv4_mapped", None) or address
    if real.is_loopback:
        return "this server itself, such as a tunnel or proxy: it can block everyone from outside"
    if real.is_private or real.is_link_local:
        return "the home network, or a container on this server"
    return "the internet"


def _device(hass: HomeAssistant, address: Address) -> str | None:
    """Return the name that a device on the network gives itself."""
    seen = getattr(hass.data.get("dhcp"), "address_data", None) or {}
    for data in list(seen.values()):
        if data.get("ip") == str(address):
            return _clean(data.get("hostname")) or None
    return None


def list_bans(hass: HomeAssistant) -> dict[str, Any]:
    """Return the banned addresses, newest first."""
    bans = sorted(
        _manager(hass).ip_bans_lookup.values(), key=lambda b: b.banned_at.timestamp(), reverse=True
    )
    found = []
    for ban in bans[:SHOWN]:
        item = {
            "address": str(ban.ip_address),
            "banned_at": dt_util.as_local(ban.banned_at).isoformat(timespec="minutes"),
            "from": _where(ban.ip_address),
        }
        if name := _device(hass, ban.ip_address):
            item["calls_itself"] = name
        found.append(item)
    return {"total": len(bans), "banned": found}


def _keys(text: str) -> dict[Any, Any]:
    data = yaml.safe_load(text)
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise yaml.YAMLError
    return data


def _is(key: Any, address: Address) -> bool:
    try:
        return ip_address(str(key)) == address
    except ValueError:
        return False


def _without(text: str, address: Address) -> str:
    """Take one address out of the text, and leave everything else as it is."""
    before = _keys(text)
    if not any(_is(key, address) for key in before):
        return text
    lines = text.splitlines(keepends=True)
    entries = yaml.compose(text, Loader=yaml.SafeLoader).value
    starts = [key.start_mark.line for key, _value in entries] + [len(lines)]
    drop: set[int] = set()
    for number, (key, _value) in enumerate(entries):
        if _is(key.value, address):
            drop |= set(range(starts[number], starts[number + 1]))
    after = "".join(line for n, line in enumerate(lines) if n not in drop)
    if _keys(after) != {k: v for k, v in before.items() if not _is(k, address)}:
        raise yaml.YAMLError
    return after


def _remove_from_file(path: Path, address: Address) -> None:
    for _ in range(5):
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        changed = _without(text, address)
        if changed == text:
            return
        # Home Assistant adds a new ban at the end, maybe at this very moment.
        if path.read_text(encoding="utf-8") == text:
            write_utf8_file_atomic(str(path), changed)
            return
    raise OSError


async def async_lift(hass: HomeAssistant, text: str) -> str:
    """Lift the ban of one address."""
    address = _parse(text)
    manager = _manager(hass)
    if address not in manager.ip_bans_lookup:
        raise FixError(f"{address} isn't banned. Use banned_addresses.")
    try:
        await hass.async_add_executor_job(_remove_from_file, Path(manager.path), address)
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise FixError(
            "ip_bans.yaml couldn't be changed safely, so the ban is still there. "
            "The user can take the address out of that file and restart Home Assistant."
        ) from None
    manager.ip_bans_lookup.pop(address, None)
    # Otherwise the next mistake would ban it again right away.
    hass.http.app[KEY_FAILED_LOGIN_ATTEMPTS].pop(address, None)
    return (
        f"{address} can log in again, right away and without a restart. "
        f"Still banned: {len(manager.ip_bans_lookup)}. If something there keeps using a wrong "
        "password, it gets banned again."
    )
