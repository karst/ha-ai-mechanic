"""Find out why Bluetooth doesn't work.

The Linux side reads the hardware of its machine. Home Assistant adds what it
sees itself, because a working adapter can still be out of reach for its
container. Nothing is changed. Only the fields below are passed on, checked
again here, and addresses are shortened.
"""

from __future__ import annotations

from pathlib import Path
import re
import sys
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant

from .fixes import FixError
from .yaml_files import hide_secrets

if TYPE_CHECKING:
    from .mechanic import Mechanic

ADDRESS = re.compile(r"\b(?:[0-9a-f]{2}[:_-]){4}([0-9a-f]{2})[:_-]([0-9a-f]{2})\b", re.I)
NET_ADMIN, NET_RAW = 12, 13  # what a container needs for Bluetooth

DEVICE = ("port", "id", "maker", "product", "driver")
ADAPTER = (
    "name", "port", "driver", "blocked_by_software", "blocked_by_switch",
    "seen_by_bluetooth_service", "powered", "has_address",
)
LINE = ("text", "times", "first", "last")
SHAPE: dict[str, tuple[str, ...]] = {
    "usb": DEVICE,
    "adapters": ADAPTER,
    "firmware": ("name", "present"),
    "log": LINE,
    "service_log": LINE,
}
SINGLE = {
    "system": ("name", "kernel", "virtual_machine", "up_hours"),
    "service": ("state", "starts_at_boot", "version"),
}


def _text(value: Any) -> str:
    text = "".join(c if c.isprintable() else " " for c in str(value or ""))
    return hide_secrets(ADDRESS.sub(r"(address …\1:\2)", text))[:220]


def _value(value: Any) -> Any:
    return value if isinstance(value, (bool, int, float)) else _text(value)


def _pick(item: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: _value(item[k]) for k in keys if k in item} if isinstance(item, dict) else {}


def _checked(result: dict[str, Any]) -> dict[str, Any]:
    """Keep only what is expected from the Linux side."""
    machine: dict[str, Any] = {k: _pick(result.get(k), keys) for k, keys in SINGLE.items()}
    for key, keys in SHAPE.items():
        items = result.get(key)
        machine[key] = [_pick(i, keys) for i in (items if isinstance(items, list) else [])[:40]]
    modules = result.get("modules")
    machine["modules"] = [_text(m) for m in (modules if isinstance(modules, list) else [])[:20]]
    machine["log_readable"] = result.get("log_readable") is True
    return machine


def _rights() -> dict[str, Any]:
    """Return whether Home Assistant's container may use Bluetooth."""
    result: dict[str, Any] = {
        "reaches_system_bus": Path("/run/dbus/system_bus_socket").exists()
    }
    try:
        status = Path("/proc/self/status").read_text(encoding="utf-8")
        rights = int(re.search(r"^CapEff:\s*([0-9a-f]+)", status, re.M)[1], 16)
    except (OSError, TypeError, ValueError):
        return result
    result["net_admin"] = bool(rights >> NET_ADMIN & 1)
    result["net_raw"] = bool(rights >> NET_RAW & 1)
    return result


async def _own_view(hass: HomeAssistant) -> dict[str, Any]:
    view: dict[str, Any] = {
        "container": await hass.async_add_executor_job(_rights),
        "configured": [
            {
                "title": _text(entry.title),
                "state": entry.state.value,
                "reason": _text(entry.reason),
            }
            for entry in hass.config_entries.async_entries("bluetooth")
        ],
    }
    if "bluetooth" not in hass.config.components:
        return view
    try:
        api = sys.modules["homeassistant.components.bluetooth.api"]
        found = await api._get_manager(hass).async_get_bluetooth_adapters(cached=False)  # noqa: SLF001
        view["adapters"] = [
            {
                "name": _text(name),
                "address": _text(details.get("address")),
                "maker": _text(details.get("manufacturer")),
                "product": _text(details.get("product")),
                "powered": details.get("powered"),
            }
            for name, details in found.items()
        ]
        view["scanners"] = [
            {"name": _text(s.name), "scanning": bool(s.scanning)}
            for s in api.async_current_scanners(hass)
        ]
    except Exception as err:  # noqa: BLE001 - the rest still helps
        view["adapters_error"] = type(err).__name__
    return view


async def async_diagnose(hass: HomeAssistant, mechanic: Mechanic) -> dict[str, Any]:
    """Return what the machine and Home Assistant know about Bluetooth."""
    result: dict[str, Any] = {"home_assistant": await _own_view(hass)}
    try:
        result["machine"] = _checked(await mechanic.jobs.async_ask("bluetooth"))
    except FixError as err:
        result["machine_not_read"] = str(err)
    return result
