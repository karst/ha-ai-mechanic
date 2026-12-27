"""Loads a new version of AI Mechanic while Home Assistant keeps running.

The new code is imported before the old code stops. If anything goes wrong,
the old version is put back and a restart is needed after all.
"""

from __future__ import annotations

import importlib
import json
import logging
from pathlib import Path
import sys
from types import ModuleType
from typing import Any

from homeassistant.config_entries import HANDLERS, ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.loader import (
    DATA_COMPONENTS,
    DATA_MISSING_PLATFORMS,
    async_get_integration,
)

from .const import DOMAIN, SHELL_VERSION

_LOGGER = logging.getLogger(__name__)
PACKAGE = __package__ or f"custom_components.{DOMAIN}"
FIXED_KEYS = ("requirements", "dependencies", "after_dependencies")

type Modules = dict[str, ModuleType]


def _take_modules() -> Modules:
    names = [n for n in sys.modules if n == PACKAGE or n.startswith(f"{PACKAGE}.")]
    return {name: sys.modules.pop(name) for name in names}


def _put_back(old: Modules) -> None:
    _take_modules()
    sys.modules.update(old)
    parent, _, name = PACKAGE.rpartition(".")
    setattr(sys.modules[parent], name, old[PACKAGE])
    if flow := old.get(f"{PACKAGE}.config_flow"):
        HANDLERS[DOMAIN] = flow.MechanicConfigFlow


def _import_new(folder: Path) -> Modules:
    """Import every new file. Returns the old modules."""
    old = _take_modules()
    try:
        importlib.invalidate_caches()
        importlib.import_module(PACKAGE)
        for file in folder.glob("*.py"):
            if file.stem != "__init__":
                importlib.import_module(f"{PACKAGE}.{file.stem}")
    except BaseException:
        _put_back(old)
        raise
    return old


def _same_base(folder: Path, manifest: dict[str, Any]) -> bool:
    new = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    return all(
        sorted(new.get(k) or []) == sorted(manifest.get(k) or []) for k in FIXED_KEYS
    )


def _forget_cached(hass: HomeAssistant) -> dict[str, Any]:
    def mine(name: str) -> bool:
        return name == DOMAIN or name.startswith(f"{DOMAIN}.")

    missing = hass.data[DATA_MISSING_PLATFORMS]
    for name in [n for n in missing if mine(n)]:
        missing.pop(name)
    cache = hass.data[DATA_COMPONENTS]
    return {name: cache.pop(name) for name in [n for n in cache if mine(n)]}


async def async_hot_reload(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Switch to the code on disk. Returns False if a restart is needed."""
    integration = await async_get_integration(hass, DOMAIN)
    folder = Path(integration.file_path)
    try:
        if not await hass.async_add_executor_job(
            _same_base, folder, dict(integration.manifest)
        ):
            return False
        old = await hass.async_add_executor_job(_import_new, folder)
    except Exception:
        _LOGGER.exception("The new version can't be loaded")
        return False

    if sys.modules[f"{PACKAGE}.const"].SHELL_VERSION != SHELL_VERSION:
        _put_back(old)
        return False

    try:
        stopped = await hass.config_entries.async_unload(entry.entry_id)
    except Exception:
        _LOGGER.exception("The old version didn't stop")
        stopped = False
    if not stopped:
        _put_back(old)
        return False

    cached = _forget_cached(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    if entry.state is ConfigEntryState.LOADED:
        _clear_restart_repair(hass)
        return True

    _LOGGER.error("The new version didn't start, going back to the old one")
    await hass.config_entries.async_unload(entry.entry_id)
    _forget_cached(hass)
    _put_back(old)
    hass.data[DATA_COMPONENTS].update(cached)
    await hass.config_entries.async_setup(entry.entry_id)
    return False


def _clear_restart_repair(hass: HomeAssistant) -> None:
    """Remove the Marketplace's request for a restart."""
    for domain, issue_id in list(ir.async_get(hass).issues):
        issue = ir.async_get(hass).async_get_issue(domain, issue_id)
        if (
            domain == "marketplace"
            and issue_id.startswith("restart_required_")
            and issue
            and issue.issue_domain == DOMAIN
        ):
            ir.async_delete_issue(hass, domain, issue_id)
