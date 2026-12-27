"""Start, stop, restart and update containers, always after the user's approval.

Starting and stopping goes through the Docker access Home Assistant has.
Updating a Compose project needs its files, so the Linux side does that: it
picks up a job here and reports back. A job is only ever a project name, and
the Linux side checks for itself that Docker knows that project.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any
import uuid

from homeassistant.core import HomeAssistant

from .containers import (
    CONTAINER_ID,
    NAME,
    _monitor_config,
    _session,
    _summary,
    async_overview,
)
from .fixes import FixError

if TYPE_CHECKING:
    from .mechanic import Mechanic

_LOGGER = logging.getLogger(__name__)
ACTIONS = ("start", "stop", "restart")
SETTLE = 5  # seconds between looks at a container that is starting
HOME_ASSISTANT = re.compile(r"(?:^|-)home-?assistant$", re.I)
DOCKER_PROXY = re.compile(r"socket-?proxy|docker-?proxy", re.I)

WORKER_SEEN_WITHIN = 180
PICK_UP_WITHIN = 600
FINISH_WITHIN = 3600
REASONS = {
    "unknown_project": "Docker doesn't know that project on the Linux machine.",
    "files_missing": "its compose file isn't where Docker says it is.",
    "no_permission": "the Linux side has no permission to use Docker.",
    "no_space": "the disk is full.",
    "rate_limit": "Docker Hub doesn't allow more downloads right now. Try again later.",
    "not_found": "one of its images doesn't exist or needs a login.",
    "network": "the download failed. Check the internet connection.",
    "port_in_use": "a port it needs is used by something else.",
    "bad_file": "there is a mistake in its compose file.",
    "too_slow": "it took too long and was stopped.",
    "other": "Docker reported an error. Run it on the server to see which.",
}


def _is_home_assistant(container: dict[str, Any]) -> bool:
    image = container["image"].rsplit("/", 1)[-1].split(":")[0]
    return bool(HOME_ASSISTANT.search(image) or HOME_ASSISTANT.search(container["name"]))


def _check(container: dict[str, Any], action: str) -> None:
    """Refuse what the user couldn't undo from Telegram."""
    if _is_home_assistant(container):
        raise FixError(
            "Use restart_home_assistant for this."
            if action == "restart"
            else "Home Assistant can't be stopped from here, because then nothing "
            "could start it again."
        )
    if action != "start" and DOCKER_PROXY.search(f"{container['name']} {container['image']}"):
        raise FixError("I need this container to reach Docker, so it stays on.")


async def async_control(hass: HomeAssistant, name: str, action: str) -> str:
    """Start, stop or restart one container."""
    if action not in ACTIONS:
        raise FixError("Choose start, stop or restart.")
    root = Path(hass.config.config_dir).resolve()
    configs = await hass.async_add_executor_job(_monitor_config, root)
    urls = {str(c["url"]) if c.get("url") else None for c in configs} or {None}
    for url in sorted(urls, key=str):
        try:
            result = await _control(url, name, action)
        except FixError:
            raise
        except Exception as err:  # noqa: BLE001
            raise FixError(f"Docker can't be reached ({type(err).__name__}).") from None
        if result:
            return result
    raise FixError("There is no container with exactly that name. Use list_containers.")


async def _control(url: str | None, name: str, action: str) -> str | None:
    session, base = _session(url)
    async with session:
        async with session.get(f"{base}/containers/json", params={"all": "1"}) as answer:
            if answer.status != 200:
                raise FixError(f"Docker refused the request (status {answer.status}).")
            items = await answer.json()
        item = next((i for i in items if f"/{name}" in (i.get("Names") or [])), None)
        if item is None or not CONTAINER_ID.fullmatch(str(item.get("Id"))):
            return None
        _check(_summary(item, None), action)
        address = f"{base}/containers/{item['Id']}"
        async with session.post(f"{address}/{action}") as answer:
            if answer.status == 304:
                return f"{name} was already {'running' if action == 'start' else 'stopped'}."
            if answer.status == 403:
                raise FixError("The Docker access of Home Assistant is read-only.")
            if answer.status != 204:
                raise FixError(f"Docker couldn't {action} {name} (status {answer.status}).")
        now: dict[str, Any] = {}
        for _ in range(6):
            async with session.get(f"{address}/json") as answer:
                if answer.status != 200:
                    break
                full = await answer.json()
            state = (full.get("State") or {}).get("Status")
            now = _summary({**item, "State": state}, full)
            if now["state"] != "restarting" and now["health"] != "starting":
                break
            await asyncio.sleep(SETTLE)
    if not now:
        return f"Done, but I couldn't check how {name} is doing."
    return f"{name} is now {now['state']} ({now['health']})."


class ComposeJobs:
    """Updates of Compose projects, done by the Linux side."""

    def __init__(self, mechanic: Mechanic) -> None:
        """Initialize."""
        self._mechanic = mechanic
        self._worker_seen: float | None = None
        self._preparing = False

    @property
    def _job(self) -> dict[str, Any] | None:
        return self._mechanic.stored["job"]

    async def _set(self, job: dict[str, Any] | None) -> None:
        self._mechanic.stored["job"] = job
        await self._mechanic.async_save()

    async def async_start_update(self, project: str) -> str:
        """Ask the Linux side to update a project."""
        if self._job or self._preparing:
            raise FixError("Another project is still being updated.")
        if (
            self._worker_seen is None
            or time.monotonic() - self._worker_seen > WORKER_SEEN_WITHIN
        ):
            raise FixError(
                "The Linux side isn't ready for this. If I have just started, try "
                "again in a minute. Otherwise update the Linux side first."
            )
        overview = await async_overview(self._mechanic.hass)
        own = [c for c in overview["containers"] if c["project"] == project]
        if not own or not NAME.fullmatch(project):
            projects = sorted({c["project"] for c in overview["containers"] if c["project"]})
            raise FixError(f"There is no such project. Choose from: {', '.join(projects)}.")
        if any(_is_home_assistant(c) for c in own):
            self._preparing = True
            self._mechanic.hass.async_create_background_task(
                self._back_up_first(project), "ai_mechanic backup before update"
            )
            return (
                "This project has Home Assistant in it, so it makes a backup first. "
                "Home Assistant restarts during the update and reports afterwards."
            )
        await self._queue(project)
        return (
            f"Started updating {project} ({len(own)} containers). It finishes by "
            "itself, and Home Assistant sends the result. Don't wait for it."
        )

    async def _queue(self, project: str) -> None:
        await self._set(
            {"id": uuid.uuid4().hex, "project": project, "state": "new", "at": time.time()}
        )

    async def _back_up_first(self, project: str) -> None:
        try:
            await self._mechanic.hass.services.async_call(
                "backup", "create_automatic", blocking=True
            )
            await self._queue(project)
        except Exception:  # noqa: BLE001
            _LOGGER.warning("No backup could be made before updating a project")
            await self._mechanic.async_tell(
                f"❌ {project} wasn't updated, because no backup of Home Assistant "
                "could be made. Set up automatic backups in Settings > System > Backups."
            )
        finally:
            self._preparing = False

    async def async_worker(self, body: dict[str, Any]) -> dict[str, Any]:
        """Hand out a job, or take the result of one."""
        self._worker_seen = time.monotonic()
        job = self._job
        if isinstance(result := body.get("result"), dict):
            if job and result.get("id") == job["id"]:
                await self._set(None)
                self._mechanic.hass.async_create_background_task(
                    self._report(job["project"], result), "ai_mechanic project result"
                )
            return {"ok": True}
        if job and job["state"] == "new":
            await self._set({**job, "state": "sent", "at": time.time()})
            return {"ok": True, "job": {"id": job["id"], "project": job["project"]}}
        return {"ok": True}

    async def async_check_late(self) -> str | None:
        """Give up on a job that nobody finishes."""
        if not (job := self._job):
            return None
        age = time.time() - job["at"]
        if job["state"] == "new" and age > PICK_UP_WITHIN:
            await self._set(None)
            return f"❌ {job['project']} wasn't updated: my Linux side didn't respond."
        if job["state"] == "sent" and age > FINISH_WITHIN:
            await self._set(None)
            return (
                f"⚠️ I never heard how the update of {job['project']} went. "
                'Ask me "are all my containers healthy?"'
            )
        return None

    async def _report(self, project: str, result: dict[str, Any]) -> None:
        reason = result.get("reason")
        text = f"✅ {project} is updated."
        if result.get("ok") is not True:
            text = f"❌ {project} wasn't fully updated: {REASONS.get(reason, REASONS['other'])}"
        else:
            changed = result.get("changed")
            names = [
                n
                for n in (changed if isinstance(changed, list) else [])
                if isinstance(n, str) and NAME.fullmatch(n)
            ]
            text += (
                f" Renewed: {', '.join(names[:15])}."
                if names
                else " Everything already had the newest version."
            )
        await self._mechanic.async_tell(f"{text}\n{await self._health(project)}")

    async def _health(self, project: str) -> str:
        own: list[dict[str, Any]] = []
        for _ in range(24):
            try:
                overview = await async_overview(self._mechanic.hass)
            except FixError as err:
                return f"I couldn't check its containers: {err}"
            own = [c for c in overview["containers"] if c["project"] == project]
            if not any(c["state"] == "restarting" or c["health"] == "starting" for c in own):
                break
            await asyncio.sleep(SETTLE)
        bad = [
            f"{c['name']} ({c['health'] if c['state'] == 'running' else c['state']})"
            for c in own
            if c["state"] != "running" or c["health"] in ("unhealthy", "starting")
        ]
        if bad:
            return f"⚠️ Needs attention: {', '.join(bad)}."
        return f"All {len(own)} containers are running."
