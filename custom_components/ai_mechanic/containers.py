"""A read-only overview of Docker containers.

Docker's answers hold passwords and API keys, for example in commands and
environment variables. They stay in this file: _summary copies only a few
harmless fields, and nothing else is returned or logged. Only GET requests to
two fixed addresses are made, so nothing can be started, stopped or changed.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
import re
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout, TCPConnector, UnixConnector

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .fixes import FixError
from .yaml_files import _files, _parse, _read

SOCKETS = ("/run/docker.sock", "/var/run/docker.sock")
CONTAINER_ID = re.compile(r"[0-9a-f]{12,64}")
NAME = re.compile(r"[\w][\w.-]{0,127}")
IMAGE = re.compile(r"[\w][\w./:-]{0,199}")
STATES = {"created", "running", "paused", "restarting", "removing", "exited", "dead"}
HEALTH = {"starting", "healthy", "unhealthy"}
PROJECT_LABEL = "com.docker.compose.project"
SERVICE_LABEL = "com.docker.compose.service"


def _monitor_config(root: Path) -> list[dict[str, Any]]:
    """Return the monitor_docker settings from the user's YAML files."""
    found: list[dict[str, Any]] = []
    for path in _files(root):
        text = _read(path)
        if "monitor_docker" not in text:
            continue
        try:
            value = _parse(path, text).get("monitor_docker")
        except FixError:
            continue
        found += [
            v for v in (value if isinstance(value, list) else [value]) if isinstance(v, dict)
        ]
    return found


def _names(config: dict[str, Any], key: str) -> set[str]:
    value = config.get(key) or []
    return {str(v) for v in (value if isinstance(value, list) else [value])}


def _session(url: str | None) -> tuple[ClientSession, str]:
    timeout = ClientTimeout(total=25)
    if url and (host := re.fullmatch(r"(?:tcp|http)://([\w.-]+:\d{1,5})/?", url)):
        return ClientSession(connector=TCPConnector(limit=5), timeout=timeout), (
            f"http://{host[1]}"
        )
    if url and url.startswith("unix:"):
        paths = ["/" + url.removeprefix("unix:").lstrip("/")]
    elif url:
        raise FixError("I can't use this kind of Docker address in monitor_docker.")
    else:
        paths = list(SOCKETS)
    for path in paths:
        if Path(path).is_socket():
            return ClientSession(
                connector=UnixConnector(path, limit=5), timeout=timeout
            ), "http://docker"
    raise FixError("Home Assistant has no access to Docker: the socket isn't there.")


def _match(pattern: re.Pattern[str], value: Any) -> str | None:
    return value if isinstance(value, str) and pattern.fullmatch(value) else None


def _uptime(started: Any) -> str | None:
    if not isinstance(started, str) or not (since := dt_util.parse_datetime(started)):
        return None
    now = dt_util.utcnow()
    if since.year < 2000 or since > now + timedelta(minutes=5):
        return None
    minutes = max(int((now - since).total_seconds() // 60), 0)
    if minutes < 120:
        return f"{minutes} minutes"
    if minutes < 48 * 60:
        return f"{minutes // 60} hours"
    return f"{minutes // 1440} days"


def _summary(item: dict[str, Any], full: dict[str, Any] | None) -> dict[str, Any]:
    """Copy the allowed fields, and only if they look as expected."""
    names = item.get("Names") or [""]
    state = item.get("State")
    found: dict[str, Any] = {
        "name": _match(NAME, str(names[0]).lstrip("/")) or "(unusual name)",
        "project": _match(NAME, (item.get("Labels") or {}).get(PROJECT_LABEL)),
        "service": _match(NAME, (item.get("Labels") or {}).get(SERVICE_LABEL)),
        "image": _match(IMAGE, str(item.get("Image")).split("@")[0]) or "(unnamed)",
        "state": state if state in STATES else "unknown",
        "id": (_match(CONTAINER_ID, item.get("Id")) or "")[:12],
    }
    if full is None:
        return found | {"health": "unknown"}
    details = full.get("State") or {}
    health = (details.get("Health") or {}).get("Status")
    found["health"] = health if health in HEALTH else "no health check"
    if isinstance(restarts := full.get("RestartCount"), int):
        found["restarts"] = restarts
    if state == "running":
        found["uptime"] = _uptime(details.get("StartedAt"))
    return found


async def _fetch(url: str | None) -> list[dict[str, Any]]:
    session, base = _session(url)
    try:
        async with session:
            async with session.get(f"{base}/containers/json", params={"all": "1"}) as answer:
                if answer.status != 200:
                    raise FixError(f"Docker refused the request (status {answer.status}).")
                items = await answer.json()

            async def one(item: dict[str, Any]) -> dict[str, Any]:
                full = None
                if container_id := _match(CONTAINER_ID, item.get("Id")):
                    try:
                        async with session.get(
                            f"{base}/containers/{container_id}/json"
                        ) as answer:
                            if answer.status == 200:
                                full = await answer.json()
                    except (ClientError, OSError, TimeoutError, ValueError):
                        pass  # it can be gone already, the rest still helps
                return _summary(item, full)

            return await asyncio.gather(*(one(i) for i in items))
    except FixError:
        raise
    except Exception as err:  # noqa: BLE001
        # Only the type: the message could hold a part of Docker's answer.
        raise FixError(f"Docker can't be reached ({type(err).__name__}).") from None


async def async_overview(hass: HomeAssistant) -> dict[str, Any]:
    """Return all containers, and how that compares to Monitor Docker."""
    root = Path(hass.config.config_dir).resolve()
    configs = await hass.async_add_executor_job(_monitor_config, root)
    urls = {str(c["url"]) if c.get("url") else None for c in configs} or {None}
    found: list[dict[str, Any]] = []
    not_found: set[str] = set()
    for url in sorted(urls, key=str):
        containers = await _fetch(url)
        names = {c["name"] for c in containers}
        own = [c for c in configs if (str(c["url"]) if c.get("url") else None) == url]
        monitored: set[str] = set()
        for config in own:
            listed = _names(config, "containers")
            monitored |= (listed & names or set()) if listed else names
            monitored -= _names(config, "containers_exclude")
            not_found |= {n for n in listed - names if NAME.fullmatch(n)}
        found += [{**c, "monitored": c["name"] in monitored} for c in containers]

    # Trouble first, then what isn't monitored yet.
    def trouble(c: dict[str, Any]) -> bool:
        return c["state"] != "running" or c["health"] == "unhealthy"

    found.sort(key=lambda c: (not trouble(c), c["monitored"], c["name"]))
    return {
        "checked": datetime.now().strftime("%H:%M"),
        "total": len(found),
        "running": sum(c["state"] == "running" for c in found),
        "need_attention": [c["name"] for c in found if trouble(c)],
        "not_monitored": [c["name"] for c in found if not c["monitored"]],
        "in_monitor_docker_but_not_found": sorted(not_found),
        "containers": found,
    }
