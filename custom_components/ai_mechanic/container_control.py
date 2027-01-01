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

from homeassistant.core import HomeAssistant, callback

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
    "too_complex": "its compose file is written in a way that I can't change safely.",
    "no_service": "that service isn't in the compose file.",
    "old_differs": "it has another value now. Look at the settings again.",
    "no_write": "the Linux side may not write to that compose file.",
    "not_allowed": "that change isn't allowed.",
    "no_healthcheck": "it has no healthcheck in its compose file.",
    "changed_since": "the compose file has changed since, so it was left alone.",
    "old_bun": "Bun is too old on the Linux machine. Run: bun upgrade",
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


# The only settings of a compose file that can be seen or changed. The Linux
# side has the same list and checks everything again.
SETTINGS = {
    "version": re.compile(r"\w[\w.-]{0,127}"),
    "restart": re.compile(r"no|always|unless-stopped|on-failure(?::\d{1,2})?"),
    "memory": re.compile(r"[1-9]\d{0,5}(?:\.\d{1,2})?[mgMG]"),
    "cpus": re.compile(r"(?:[1-9]\d?|0)(?:\.\d{1,2})?"),
    "timezone": re.compile(r"[A-Z][A-Za-z_]*(?:/[A-Z][A-Za-z_+-]*\d{0,2}){0,2}"),
    "healthcheck": re.compile(r"on|off"),
}
SHOWN_AS_IS = {"not set", "(from a variable)", "(something else)", "pinned by digest"}
READ_WITHIN = 45
WAIT_FOR_WORK = 25
READY_WITHIN = 60


class ComposeJobs:
    """Work on Compose projects, done by the Linux side."""

    def __init__(self, mechanic: Mechanic) -> None:
        """Initialize."""
        self._mechanic = mechanic
        self._worker_seen: float | None = None
        self._preparing = False
        self._abilities: set[str] = set()
        self._wake = asyncio.Event()
        self._stopped = False
        self._question: dict[str, Any] | None = None
        self._answer: asyncio.Future[dict[str, Any]] | None = None

    @callback
    def stop(self, _event: Any = None) -> None:
        """Let go of a Linux side that is waiting for work."""
        self._stopped = True
        self._wake.set()

    @property
    def _job(self) -> dict[str, Any] | None:
        return self._mechanic.stored["job"]

    async def _set(self, job: dict[str, Any] | None) -> None:
        self._mechanic.stored["job"] = job
        await self._mechanic.async_save()

    async def async_start_update(self, project: str) -> str:
        """Ask the Linux side to update a project."""
        self._check_ready("update")
        own = await self._containers(project)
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

    def _check_ready(self, ability: str) -> None:
        if self._job or self._preparing:
            raise FixError("The Linux side is still busy with another project.")
        if (
            self._worker_seen is None
            or time.monotonic() - self._worker_seen > WORKER_SEEN_WITHIN
            or ability not in self._abilities
        ):
            raise FixError(
                "The Linux side isn't ready for this. If I have just started, try "
                "again in a minute. Otherwise update the Linux side first."
            )

    async def async_wait_ready(self) -> None:
        """Wait until the Linux side has asked for work, just after a start."""
        for _ in range(READY_WITHIN):
            if self._worker_seen is not None:
                return
            await asyncio.sleep(1)

    async def _containers(self, project: str) -> list[dict[str, Any]]:
        overview = await async_overview(self._mechanic.hass)
        own = [c for c in overview["containers"] if c["project"] == project]
        if not own or not NAME.fullmatch(project):
            projects = sorted({c["project"] for c in overview["containers"] if c["project"]})
            raise FixError(f"There is no such project. Choose from: {', '.join(projects)}.")
        return own

    async def _queue(self, project: str, kind: str = "update", **more: str) -> str:
        job_id = uuid.uuid4().hex
        await self._set(
            {
                "id": job_id,
                "kind": kind,
                "project": project,
                "state": "new",
                "at": time.time(),
                **more,
            }
        )
        self._wake.set()
        return job_id

    async def async_settings(self, project: str) -> dict[str, dict[str, str]]:
        """Return the safe settings of every service in a project."""
        self._check_ready("settings")
        await self._containers(project)
        services = (await self.async_ask("settings", project=project)).get("services")
        return {
            name: {
                key: self._shown(key, settings.get(key)) for key in SETTINGS
            }
            for name, settings in (services if isinstance(services, dict) else {}).items()
            if NAME.fullmatch(name) and isinstance(settings, dict)
        }

    async def async_ask(
        self, kind: str, within: float | None = None, **more: str
    ) -> dict[str, Any]:
        """Let the Linux side look something up, and wait for the answer."""
        self._check_ready(kind)
        if self._answer and not self._answer.done():
            raise FixError("I'm already looking something up. Try again in a moment.")
        self._answer = asyncio.get_running_loop().create_future()
        self._question = {"id": uuid.uuid4().hex, "kind": kind, **more}
        self._wake.set()
        try:
            async with asyncio.timeout(within or READ_WITHIN):
                result = await self._answer
        except TimeoutError:
            raise FixError("The Linux side didn't answer. Try again in a minute.") from None
        finally:
            self._question = self._answer = None
        if result.get("ok") is not True:
            raise FixError(f"That didn't work: {self._reason(result)}")
        return result

    @staticmethod
    def _shown(key: str, value: Any) -> str:
        if isinstance(value, str) and (
            value in SHOWN_AS_IS or SETTINGS[key].fullmatch(value)
        ):
            return value
        return "(something else)"

    async def async_change(
        self, project: str, service: str, setting: str, old: str, new: str
    ) -> str:
        """Change one safe setting and renew that container."""
        self._check_ready("change")
        if setting not in SETTINGS:
            raise FixError(f"Only these settings can be changed: {', '.join(SETTINGS)}.")
        if not SETTINGS[setting].fullmatch(new):
            raise FixError(f"'{new[:40]}' isn't a valid value for {setting}.")
        if not NAME.fullmatch(service):
            raise FixError("There is no such service. Use compose_settings.")
        if old == new:
            raise FixError("It has that value already.")
        own = await self._containers(project)
        if any(_is_home_assistant(c) and service in (c["name"], c["service"]) for c in own):
            raise FixError("The settings of Home Assistant itself have to be changed by hand.")
        await self._queue(
            project, "change", service=service, setting=setting, old=old, value=new
        )
        return (
            f"Started. {service} restarts with the new setting, and Home Assistant "
            "sends the result. If it fails, the file is put back. Don't wait for it."
        )

    async def async_undo(self, saved: dict[str, Any]) -> str:
        """Put a compose file back to how it was before a change."""
        self._check_ready("undo")
        await self._queue(
            saved["project"], "undo", service=saved["service"], change=saved["change"]
        )
        return "Started putting it back. Home Assistant sends the result."

    @staticmethod
    def _reason(result: dict[str, Any]) -> str:
        reason = result.get("reason")
        return REASONS.get(reason if isinstance(reason, str) else "", REASONS["other"])

    async def _back_up_first(self, project: str) -> None:
        try:
            # Here, because updates needs the scanner and that may need this.
            from .updates import async_back_up  # noqa: PLC0415

            await async_back_up(self._mechanic.hass)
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
        abilities = body.get("abilities")
        # Version 0.14 could only update, and doesn't look at the kind of job.
        self._abilities = (
            {str(a) for a in abilities} if isinstance(abilities, list) else {"update"}
        )
        if "result" not in body and body.get("wait") is True:
            await self._wait_for_work()
            self._worker_seen = time.monotonic()
        if self._stopped:
            return {"ok": True}
        job = self._job
        if isinstance(result := body.get("result"), dict):
            if self._answer and self._question and result.get("id") == self._question["id"]:
                if not self._answer.done():
                    self._answer.set_result(result)
            elif job and result.get("id") == job["id"]:
                await self._set(None)
                self._mechanic.hass.async_create_background_task(
                    self._report(job, result), "ai_mechanic project result"
                )
            return {"ok": True}
        if (
            self._question
            and not self._question.get("sent")
            and self._question["kind"] in self._abilities
        ):
            question = dict(self._question)
            self._question["sent"] = True
            return {"ok": True, "job": question}
        if (
            job
            and job["state"] == "new"
            and job.get("kind", "update") in self._abilities
        ):
            await self._set({**job, "state": "sent", "at": time.time()})
            return {
                "ok": True,
                "job": {k: v for k, v in job.items() if k not in ("state", "at")},
            }
        return {"ok": True}

    async def _wait_for_work(self) -> None:
        """Keep the Linux side waiting for a moment, so that work starts at once."""
        if self._question or (self._job and self._job["state"] == "new"):
            return
        self._wake.clear()
        if self._stopped:
            return
        try:
            async with asyncio.timeout(WAIT_FOR_WORK):
                await self._wake.wait()
        except TimeoutError:
            pass

    async def async_check_late(self) -> str | None:
        """Give up on a job that nobody finishes."""
        if not (job := self._job):
            return None
        age = time.time() - job["at"]
        if job["state"] == "new" and age > PICK_UP_WITHIN:
            await self._set(None)
            return f"❌ Nothing changed in {job['project']}: my Linux side didn't respond."
        if job["state"] == "sent" and age > FINISH_WITHIN:
            await self._set(None)
            return (
                f"⚠️ I never heard how the work on {job['project']} went. "
                'Ask me "are all my containers healthy?"'
            )
        return None

    async def _report(self, job: dict[str, Any], result: dict[str, Any]) -> None:
        project = job["project"]
        if job.get("kind", "update") != "update":
            await self._report_change(job, result)
            return
        text = f"✅ {project} is updated."
        if result.get("ok") is not True:
            text = f"❌ {project} wasn't fully updated: {self._reason(result)}"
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

    async def _report_change(self, job: dict[str, Any], result: dict[str, Any]) -> None:
        service = job["service"]
        if result.get("ok") is not True:
            text = f"❌ {service} wasn't changed: {self._reason(result)}"
            if result.get("put_back") is True:
                text += " The compose file is back to how it was."
        elif job["kind"] == "undo":
            text = f"✅ {service} is back to how it was."
        else:
            text = f"✅ {service}: {job['setting']} is now {job['value']} (was {job['old']})."
            await self._mechanic.async_changed(
                {
                    "kind": "compose",
                    "project": job["project"],
                    "service": service,
                    "change": job["id"],
                }
            )
        await self._mechanic.async_tell(f"{text}\n{await self._health(job['project'])}")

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
