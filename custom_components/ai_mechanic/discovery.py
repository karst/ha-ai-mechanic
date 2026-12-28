"""Devices that Home Assistant has noticed, but that aren't set up yet.

This only reads what Home Assistant has collected by itself. Nothing is sent to
the network, and nothing is paired or added. Each source is optional and only
read if it is running, so this doesn't depend on any of those integrations.
"""

from __future__ import annotations

from collections.abc import Iterable
from fnmatch import fnmatch
import hashlib
import ipaddress
import logging
import re
import sys
from typing import Any
from urllib.parse import urlsplit

from homeassistant.config_entries import DEFAULT_DISCOVERY_UNIQUE_ID
from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.loader import (
    async_get_bluetooth,
    async_get_dhcp,
    async_get_integrations,
    async_get_ssdp,
    async_get_zeroconf,
)

_LOGGER = logging.getLogger(__name__)
SHOWN = 40
REMEMBERED = 1000
NAMED = 3
DISCOVERY = {
    "bluetooth", "dhcp", "discovery", "hardware", "hassio", "homekit",
    "integration_discovery", "mqtt", "ssdp", "usb", "zeroconf",
}
# These are only visible while they are being paired.
PAIRING = {"zha": "Zigbee", "zwave_js": "Z-Wave", "matter": "Matter", "thread": "Thread"}
HOST_KEYS = {"host", "hosts", "ip", "ip_address", "address", "url", "base_url", "mac"}
MODEL_KEYS = ("manufacturer", "vendor", "ty", "md", "model", "product", "fn")
# Words that say nothing about which integration fits.
GENERIC = {
    "device", "devices", "home", "house", "smart", "server", "local", "wifi", "wlan",
    "light", "lamp", "switch", "sensor", "plug", "camera", "speaker", "printer",
    "espressif", "intel", "realtek", "raspberry", "technology", "technologies",
    "electronics", "limited", "corporation", "corp", "company", "international",
    "systems", "networks", "communications", "assistant", "homeassistant", "android",
    "living", "room", "kitchen", "bedroom", "bathroom", "attic", "garden", "http",
}


def _clean(value: Any) -> str:
    """Names come from the devices themselves, so keep them short and plain."""
    if isinstance(value, bytes):
        value = value.decode("utf-8", "replace")
    return " ".join(re.sub(r"[^\w\s.,:()&+'/-]", " ", str(value or "")).split())[:80]


def _mac(value: Any) -> str:
    plain = re.sub(r"[^0-9a-f]", "", str(value).lower())
    return plain if len(plain) == 12 else ""


# What was listed before


def _key(*parts: Any) -> str:
    """Recognize a device later, without keeping its address."""
    return hashlib.sha256("|".join(map(str, parts)).lower().encode()).hexdigest()[:16]


def _remember(told: dict[str, Any], kind: str, devices: list[tuple[set[str], Any]]) -> list[bool]:
    """Remember these devices, and return which ones weren't listed before.

    The first time, nothing counts as new.
    """
    before = told.get(kind)
    new = [before is not None and not keys & set(before) for keys, _device in devices]
    now = [key for keys, _device in devices for key in sorted(keys)]
    told[kind] = list(dict.fromkeys([*reversed(now), *reversed(before or [])]))[:REMEMBERED][::-1]
    return new


def _waiting(hass: HomeAssistant) -> list[tuple[set[str], dict[str, str]]]:
    """Return what Home Assistant offers to add under Devices & services."""
    found = []
    for flow in hass.config_entries.flow.async_progress():
        context, domain = flow["context"], flow["handler"]
        if context.get("source") not in DISCOVERY:
            continue
        name = _clean((context.get("title_placeholders") or {}).get("name"))
        unique = context.get("unique_id")
        if not unique or unique == DEFAULT_DISCOVERY_UNIQUE_ID:
            unique = name
        found.append(
            (
                {_key(domain, unique)},
                {"name": name or domain, "integration": domain, "found_by": context["source"]},
            )
        )
    return found


async def async_new_devices(hass: HomeAssistant, told: dict[str, Any]) -> str | None:
    """Return a line for the daily report if there is a device to add."""
    first = told.get("waiting") is None
    waiting = _waiting(hass)
    new = _remember(told, "waiting", waiting)
    if first:
        if not waiting:
            return None
        what = "1 device" if len(waiting) == 1 else f"{len(waiting)} devices"
        return f"📡 {what} can be added to Home Assistant. Ask me which."
    devices = [device for (_keys, device), is_new in zip(waiting, new, strict=True) if is_new]
    if not devices:
        return None
    known = await async_get_integrations(hass, {d["integration"] for d in devices})
    names = []
    for device in devices[:NAMED]:
        title = getattr(known.get(device["integration"]), "name", device["integration"])
        same = device["name"].lower() in (title.lower(), device["integration"])
        names.append(title if same else f"{device['name']} ({title})")
    if (more := len(devices) - NAMED) > 0:
        names.append(f"{more} more")
    return (
        f"📡 New device{'s' if len(devices) > 1 else ''} found: {', '.join(names)}. "
        "You can add this under Settings > Devices & services."
    ).replace("add this", "add them" if len(devices) > 1 else "add it")


# What is set up already


class _Known:
    """Everything that says that a device is in Home Assistant already."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.macs: set[str] = set()
        self.hosts: set[str] = set()
        self.ids: set[str] = set()
        for device in dr.async_get(hass).devices.values():
            self.macs |= {_mac(value) for _kind, value in device.connections}
            self.macs |= {_mac(i[1]) for i in device.identifiers if len(i) > 1}
            if device.configuration_url:
                self._host(str(device.configuration_url))
        # Ignored discoveries are entries too, and the user doesn't want those.
        for entry in hass.config_entries.async_entries():
            if entry.unique_id:
                self.macs.add(_mac(entry.unique_id))
                self.ids.add(str(entry.unique_id).lower())
            for data in (entry.data, entry.options):
                self._walk(data)
        self.macs.discard("")

    def _walk(self, data: Any, wanted: bool = False) -> None:
        if isinstance(data, str) and wanted:
            self._host(data)
            self.macs.add(_mac(data))
        elif isinstance(data, (list, tuple)):
            for value in data:
                self._walk(value, wanted)
        elif hasattr(data, "items"):
            for key, value in data.items():
                self._walk(value, str(key).lower() in HOST_KEYS)

    def _host(self, value: str) -> None:
        try:
            host = urlsplit(value if "//" in value else f"//{value}").hostname
        except ValueError:
            return
        if host:
            self.hosts.add(host.lower().removesuffix(".local"))

    def has(self, mac: str, *hosts: str) -> bool:
        return mac in self.macs or any(
            h and h.lower().rstrip(".").removesuffix(".local") in self.hosts for h in hosts
        )


# Collecting


class _Found:
    """Devices on the network, put together by their address."""

    def __init__(self) -> None:
        self.devices: dict[str, dict[str, Any]] = {}

    def add(
        self, ip: str, how: str, name: str = "", maker: str = "",
        service: str = "", domains: Iterable[str] = (), mac: str = "", host: str = "",
    ) -> None:
        device = self.devices.setdefault(
            ip,
            {"names": [], "makers": [], "seen_by": set(), "services": set(),
             "domains": set(), "mac": "", "hosts": set()},
        )
        device["seen_by"].add(how)
        for key, value in (("names", _clean(name)), ("makers", _clean(maker))):
            if value and value not in device[key]:
                device[key].append(value)
        if service:
            device["services"].add(_clean(service))
        device["domains"] |= set(domains)
        device["mac"] = device["mac"] or mac
        if host:
            device["hosts"].add(host)


def _local_ip(value: Any) -> str | None:
    try:
        address = ipaddress.ip_address(str(value))
    except ValueError:
        return None
    if address.version != 4 or address.is_loopback or address.is_link_local:
        return None
    return str(address)


async def _dhcp(hass: HomeAssistant, found: _Found) -> None:
    matchers = await async_get_dhcp(hass)
    try:
        import aiooui  # noqa: PLC0415 - comes with Bluetooth

        if not aiooui.is_loaded():
            await aiooui.async_load()
        vendor = aiooui.get_vendor
    except ImportError:
        vendor = lambda _mac: ""  # noqa: E731
    for raw, data in list(hass.data["dhcp"].address_data.items()):
        mac, name, ip = _mac(raw), data["hostname"], _local_ip(data["ip"])
        if not ip:
            continue
        domains = {
            m["domain"]
            for m in matchers
            if ("hostname" in m or "macaddress" in m)
            and fnmatch(mac.upper(), str(m.get("macaddress", "*")))
            and fnmatch(name.lower(), str(m.get("hostname", "*")))
        }
        found.add(ip, "network", name, vendor(mac) or "", "", domains, mac, name)


async def _zeroconf(hass: HomeAssistant, found: _Found) -> None:
    from zeroconf import BadTypeInNameException, current_time_millis  # noqa: PLC0415
    from zeroconf.asyncio import AsyncServiceInfo  # noqa: PLC0415

    zc = hass.data["zeroconf"].zeroconf
    types = await async_get_zeroconf(hass)
    now = current_time_millis()
    for kind in hass.data["zeroconf_discovery"].zeroconf_types:
        for record in zc.cache.async_all_by_details(kind, 12, 1):  # PTR, IN
            try:
                info = AsyncServiceInfo(record.name, record.alias)
            except BadTypeInNameException:
                continue
            if not info.load_from_cache(zc, now):
                continue
            short = info.name.removesuffix(f".{info.type}")
            props = {k.lower(): v or "" for k, v in info.decoded_properties.items()}
            domains = {
                m["domain"]
                for m in types.get(info.type, [])
                if fnmatch(info.name.lower(), m.get("name", "*"))
                and all(
                    fnmatch(props.get(k.lower(), "").lower(), str(v).lower())
                    for k, v in (m.get("properties") or {}).items()
                )
            }
            maker = " ".join(dict.fromkeys(props[k] for k in MODEL_KEYS if props.get(k)))
            for address in info.parsed_addresses():
                if ip := _local_ip(address):
                    found.add(
                        ip, "mDNS", short, maker, info.type.split(".")[0], domains,
                        _mac(props.get("mac", "")), str(info.server or ""),
                    )


async def _ssdp(hass: HomeAssistant, found: _Found) -> None:
    matchers = await async_get_ssdp(hass)
    seen: list[Any] = []

    @callback
    def _collect(info: Any, _change: Any) -> None:
        seen.append(info)

    # Registering replays what is known already, after that it can stop.
    (await hass.data["ssdp"]["scanner"].async_register_callback(HassJob(_collect), None))()
    for info in seen:
        ip = _local_ip(urlsplit(str(info.ssdp_location or "")).hostname)
        if not ip:
            continue
        facts = {**info.upnp, "st": info.ssdp_st, "nt": info.ssdp_nt}
        domains = {
            domain
            for domain, options in matchers.items()
            if any(o and all(facts.get(k) == v for k, v in o.items()) for o in options)
        }
        maker = f"{info.upnp.get('manufacturer') or ''} {info.upnp.get('modelName') or ''}"
        found.add(ip, "SSDP", info.upnp.get("friendlyName") or "", maker, "", domains)


async def _bluetooth(hass: HomeAssistant, known: _Known) -> tuple[list[dict[str, Any]], int]:
    api = sys.modules["homeassistant.components.bluetooth"]
    matches = sys.modules["homeassistant.components.bluetooth.match"].ble_device_matches
    matchers = await async_get_bluetooth(hass)
    found, nameless = [], 0
    for info in api.async_discovered_service_info(hass, False):
        if known.has(_mac(info.address)):
            continue
        name = "" if _mac(info.name) == _mac(info.address) else _clean(info.name)
        domains = {m["domain"] for m in matchers if matches(m, info)}
        if not name and not domains:
            nameless += 1  # phones and watches, often of neighbors
            continue
        found.append(
            {
                # The address of some devices changes all the time.
                "keys": {_key("bluetooth", name or info.address)},
                "name": name or "(no name)",
                "manufacturer": _clean(getattr(info, "manufacturer", "")),
                "signal": info.rssi,
                "domains": domains,
            }
        )
    return sorted(found, key=lambda d: (not d["domains"], -d["signal"])), nameless


# Matching


def _marketplace(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Return the custom integrations in the catalog."""
    for entry in hass.config_entries.async_entries("marketplace"):
        registry = getattr(getattr(entry, "runtime_data", None), "repositories", None)
        found = []
        for repository in getattr(registry, "list_all", None) or []:
            data = repository.data
            if data.category != "integration" or data.archived:
                continue
            words = re.findall(
                r"[a-z0-9]+",
                f"{data.domain or ''} {data.manifest_name or ''} {' '.join(data.topics)}".lower(),
            )
            found.append(
                {
                    "name": _clean(data.manifest_name or data.domain or data.full_name),
                    "repository": data.full_name,
                    "installed": bool(data.installed),
                    "stars": data.stargazers_count,
                    "words": set(words),
                }
            )
        return found
    return []


def _suggest(catalog: list[dict[str, Any]], *texts: str) -> list[dict[str, Any]]:
    words = {
        w for w in re.findall(r"[a-z][a-z0-9]{3,}", " ".join(texts).lower()) if w not in GENERIC
    }
    fits = [c for c in catalog if words & c["words"]]
    fits.sort(key=lambda c: (-len(words & c["words"]), -c["stars"]))
    return [{k: c[k] for k in ("name", "repository", "installed")} for c in fits[:3]]


async def async_find_devices(hass: HomeAssistant, told: dict[str, Any]) -> dict[str, Any]:
    """Return what could be added, and remember what was listed."""
    known, found = _Known(hass), _Found()
    catalog = _marketplace(hass)
    set_up = {e.domain for e in hass.config_entries.async_entries(include_ignore=False)}

    waiting = _waiting(hass)[:SHOWN]

    not_checked = []
    for name, key, collect in (
        ("network (DHCP)", "dhcp", _dhcp),
        ("mDNS", "zeroconf_discovery", _zeroconf),
        ("SSDP", "ssdp", _ssdp),
    ):
        try:
            if key not in hass.data:
                raise LookupError
            await collect(hass, found)
        except LookupError:
            not_checked.append(name)
        except Exception as err:  # noqa: BLE001 - the other sources still help
            _LOGGER.warning("Couldn't read %s: %s", name, type(err).__name__)
            not_checked.append(name)
    bluetooth: list[dict[str, Any]] = []
    nameless = 0
    try:
        if "bluetooth" not in hass.config.components:
            raise LookupError
        bluetooth, nameless = await _bluetooth(hass, known)
    except Exception as err:  # noqa: BLE001
        if not isinstance(err, LookupError):
            _LOGGER.warning("Couldn't read Bluetooth: %s", type(err).__name__)
        not_checked.append("Bluetooth")

    def describe(domains: set[str], *texts: str) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if domains:
            result["integrations"] = [
                {"integration": d, "used_already": d in set_up} for d in sorted(domains)
            ]
        elif fits := _suggest(catalog, *texts):
            result["maybe_in_marketplace"] = fits
        return result

    network = []
    for ip, device in found.devices.items():
        if known.has(device["mac"], ip, *device["hosts"]):
            continue
        names = device["names"] or ["(no name)"]
        # Other names, such as "android", can belong to several devices.
        keys = {_key("host", h) for h in device["hosts"] if h.rstrip(".").endswith(".local")}
        if device["mac"]:
            keys.add(_key("mac", device["mac"]))
        network.append(
            {
                "keys": keys or {_key("name", names[0] if device["names"] else ip)},
                "name": names[0],
                "other_names": names[1:4],
                "manufacturer": " / ".join(device["makers"][:2]),
                "ip": ip,
                "seen_by": sorted(device["seen_by"]),
                "services": sorted(device["services"])[:6],
                **describe(device["domains"], *names, *device["makers"]),
            }
        )
    order = {"integrations": 0, "maybe_in_marketplace": 1}
    network.sort(key=lambda d: (min((n for k, n in order.items() if k in d), default=2), d["name"]))

    near = [
        {
            "keys": d["keys"], "name": d["name"], "manufacturer": d["manufacturer"],
            "signal": d["signal"], **describe(d["domains"], d["name"], d["manufacturer"]),
        }
        for d in bluetooth[:SHOWN]
    ]
    network_total, network = len(network), network[:SHOWN]
    for kind, group in (
        ("waiting", waiting),
        ("network", [(d.pop("keys"), d) for d in network]),
        ("bluetooth", [(d.pop("keys"), d) for d in near]),
    ):
        for (_keys, device), new in zip(group, _remember(told, kind, group), strict=True):
            if new:
                device["new"] = True

    return {
        "waiting_in_home_assistant": [device for _keys, device in waiting],
        "on_the_network": network,
        "network_total": network_total,
        "bluetooth": near,
        "bluetooth_total": len(bluetooth),
        "bluetooth_without_name": nameless,
        "could_not_check": not_checked,
        "only_visible_while_pairing": [
            {"kind": kind, "set_up": domain in set_up} for domain, kind in PAIRING.items()
        ],
        "note": "'new' means that it wasn't listed or reported before. Names come from the devices. Marketplace matches are only based on "
        "words in the name, so check them. Some devices may belong to neighbors, or "
        "be in Home Assistant already through a hub or cloud service.",
    }
