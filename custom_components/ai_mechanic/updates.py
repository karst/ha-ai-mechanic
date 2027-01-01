"""Install updates, one or many, after one approval.

Every wait has a limit, because a backup or an update that hangs must never
block the rest. What takes too long isn't cut off, since that could leave half
an update: it goes on by itself, and is reported as not finished.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from datetime import datetime, timedelta
import logging
import time
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util

from .const import PROTECTED_DOMAINS
from .discovery import _clean
from .fixes import FixError
from .scanner import is_own_update
from .yaml_files import hide_secrets

if TYPE_CHECKING:
    from .mechanic import Mechanic

_LOGGER = logging.getLogger(__name__)
CAN_INSTALL, CAN_BACK_UP = 1, 8
MAX_UPDATES = 50
BACKUP_WITHIN = 2700
BACKUP_SLOW = 600
INSTALL_WITHIN = 900
CONFIRM = 10
RECENT = timedelta(hours=1)
BUSY_CHECK = 5
NO_BACKUP = "Set up automatic backups in Settings > System > Backups."
STUCK = "If it stays stuck, a restart of Home Assistant ends it."
STEPS = {
    "home_assistant": "copying Home Assistant's files and database",
    "folders": "copying folders",
    "addons": "copying apps",
    "upload_to_agents": "sending it to where your backups are kept",
    "cleaning_up": "removing old backups",
    "finishing_file": "finishing the file",
}


# Backups


def backup_status(hass: HomeAssistant) -> dict[str, Any] | None:
    """Say what the backup of Home Assistant is doing now."""
    manager = hass.data.get("backup")
    event = getattr(manager, "last_event", None)
    if event is None:
        return None
    busy = str(getattr(event, "manager_state", "idle"))
    result: dict[str, Any] = {"busy": busy != "idle"}
    if result["busy"]:
        stage = str(getattr(event, "stage", None) or "")
        result["doing"] = STEPS.get(stage, stage.replace("_", " ") or busy.replace("_", " "))
    if last := _last_backup(hass):
        result["last_good_backup"] = dt_util.as_local(last).isoformat(timespec="minutes")
    return result


def _last_backup(hass: HomeAssistant) -> datetime | None:
    data = getattr(getattr(hass.data.get("backup"), "config", None), "data", None)
    last = getattr(data, "last_completed_automatic_backup", None)
    return last if isinstance(last, datetime) else None


def _busy(hass: HomeAssistant) -> bool:
    return bool((backup_status(hass) or {}).get("busy"))


def _recent(hass: HomeAssistant) -> bool:
    last = _last_backup(hass)
    return last is not None and dt_util.utcnow() - last < RECENT


def _step(hass: HomeAssistant) -> str:
    doing = (backup_status(hass) or {}).get("doing")
    return f" It is at: {doing}." if doing else ""


def _loose(hass: HomeAssistant, work: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
    """Start something that goes on, also when nobody waits for it anymore."""
    task = hass.async_create_background_task(work, name)
    # Otherwise a late failure is logged as an error that nobody looked at.
    task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
    return task


async def async_back_up(hass: HomeAssistant) -> None:
    """Make a backup, unless there is one from the last hour."""
    until = time.monotonic() + BACKUP_WITHIN
    late = FixError(
        f"The backup wasn't finished after {BACKUP_WITHIN // 60} minutes, so I stopped waiting."
    )
    while _busy(hass):  # someone else's, so that one will do
        if time.monotonic() > until:
            raise FixError(f"{late}{_step(hass)} {STUCK}")
        await asyncio.sleep(BUSY_CHECK)
    if _recent(hass):
        return
    task = _loose(
        hass,
        hass.services.async_call("backup", "create_automatic", blocking=True),
        "ai_mechanic backup",
    )
    await asyncio.wait({task}, timeout=max(0, until - time.monotonic()))
    if not task.done():
        raise FixError(f"{late}{_step(hass)} {STUCK}")
    if err := task.exception():
        raise FixError(f"No backup could be made: {_reason(err)}. {NO_BACKUP}")


def _reason(err: BaseException) -> str:
    text = hide_secrets(str(err)).strip().splitlines()
    return (text[0][:160].rstrip(".") if text else "") or type(err).__name__


# What can be updated


def _problem(hass: HomeAssistant, state: State | None) -> str | None:
    """Return why this can't be installed from here."""
    if state is None or state.domain != "update" or state.state != STATE_ON:
        return "there is no such update waiting"
    registry = er.async_get(hass)
    entity = registry.async_get(state.entity_id)
    if entity and entity.device_id and any(
        e.domain in PROTECTED_DOMAINS
        for e in er.async_entries_for_device(registry, entity.device_id)
    ):
        return "it is for a lock or alarm, which is off limits"
    if is_own_update(state):
        return "AI Mechanic updates itself"
    if not state.attributes.get("supported_features", 0) & CAN_INSTALL:
        return "Home Assistant can't install this one itself"
    if state.attributes.get("in_progress"):
        return "it is being installed already"
    return None


def _name(state: State) -> str:
    return _clean(state.attributes.get("title") or state.name)


def _restarts(hass: HomeAssistant, entity_id: str) -> bool:
    """Updates of the system restart Home Assistant, so they go last."""
    entity = er.async_get(hass).async_get(entity_id)
    return bool(entity and entity.platform == "hassio")


def needs_restart(hass: HomeAssistant) -> bool:
    """Return whether the Marketplace asks for a restart."""
    return any(
        domain == "marketplace" and issue_id.startswith("restart_required")
        for (domain, issue_id), issue in ir.async_get(hass).issues.items()
        if issue.active
    )


class Updates:
    """Installs the updates that the user approved."""

    def __init__(self, mechanic: Mechanic) -> None:
        """Initialize."""
        self._mechanic = mechanic
        self._hass = mechanic.hass
        self._stop = asyncio.Event()

    @property
    def _run(self) -> dict[str, Any] | None:
        return self._mechanic.stored["updating"]

    def holding(self) -> str | None:
        """Say what is running now, in words."""
        if not (run := self._run):
            return None
        if "items" not in run:  # started by an older version
            return f"the update for {run['name']}"
        minutes = int((time.time() - run["step_since"]) / 60)
        ago = f"{minutes} minutes" if minutes != 1 else "1 minute"
        if run["step"] == "backup":
            return f"the backup before the updates, for {ago} now.{_step(self._hass)}"
        ready = sum(i["state"] not in ("waiting", "running") for i in run["items"])
        return f"update {ready + 1} of {len(run['items'])}, {run['name']}, for {ago} now"

    def status(self) -> dict[str, Any]:
        """Return the waiting updates, and how far a running one is."""
        hass, run = self._hass, self._run
        waiting = []
        for state in hass.states.async_all("update"):
            if state.state != STATE_ON or is_own_update(state):
                continue
            item: dict[str, Any] = {
                "entity_id": state.entity_id,
                "name": _name(state),
                "from": _clean(state.attributes.get("installed_version")),
                "to": _clean(state.attributes.get("latest_version")),
            }
            if problem := _problem(hass, state):
                item["not_from_here"] = problem
            if (percent := state.attributes.get("update_percentage")) is not None:
                item["percent"] = percent
            waiting.append(item)
        result: dict[str, Any] = {
            "busy_with": self._mechanic.busy() or "nothing",
            "waiting": waiting,
            "backup": backup_status(hass),
            "needs_restart": needs_restart(hass),
        }
        if run and "items" in run:
            result["this_run"] = [
                {k: i[k] for k in ("name", "state", "reason") if k in i} for i in run["items"]
            ]
        return result

    async def async_begin(self, entity_ids: list[str], backup: bool) -> str:
        """Install these in the background, one after another."""
        hass = self._hass
        if busy := self._mechanic.busy():
            raise FixError(f"Something else is still running: {busy}. See updates.")
        entity_ids = list(dict.fromkeys(entity_ids))
        if not 1 <= len(entity_ids) <= MAX_UPDATES:
            raise FixError(f"Choose 1 to {MAX_UPDATES} updates.")
        items, skipped = [], []
        for entity_id in entity_ids:
            state = hass.states.get(entity_id)
            if problem := _problem(hass, state):
                skipped.append(f"{_name(state) if state else entity_id}: {problem}")
            else:
                items.append({"entity_id": entity_id, "name": _name(state), "state": "waiting"})
        if not items:
            raise FixError(f"Nothing to install. {'; '.join(skipped)}.")
        items.sort(key=lambda i: _restarts(hass, i["entity_id"]))
        now = time.time()
        self._stop.clear()
        self._mechanic.stored["updating"] = {
            "entity_id": items[0]["entity_id"],
            "name": items[0]["name"],
            "items": items,
            "step": "backup" if backup else "install",
            "step_since": now,
        }
        await self._mechanic.async_save()
        self._mechanic.entry.async_create_background_task(
            hass, self._work(backup), "ai_mechanic updates"
        )
        what = items[0]["name"] if len(items) == 1 else f"{len(items)} updates, one after another"
        text = (
            f"Started: {'a backup, then ' if backup else 'without a backup, '}{what}. Home "
            "Assistant sends one message when it's all done. Don't wait for it."
        )
        return f"{text} Left out: {'; '.join(skipped)}." if skipped else text

    def stop(self) -> str:
        """Start nothing new, and stop waiting for what runs now."""
        if not (run := self._run) or "items" not in run:
            raise FixError("There are no updates running.")
        self._stop.set()
        return (
            f"Stopping. What already started ({run['name'] if run['step'] == 'install' else 'the backup'}) "
            "can't be cut off safely, so it may still finish. Home Assistant sends a message "
            "with what was done."
        )

    async def _wait(self, task: asyncio.Task[Any], seconds: float) -> None:
        """Wait for something to finish, for the limit, or for stop."""
        stop = asyncio.ensure_future(self._stop.wait())
        try:
            await asyncio.wait({task, stop}, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stop.cancel()

    async def _work(self, backup: bool) -> None:
        run = self._run
        problem = None
        try:
            if backup:
                problem = await self._back_up(run)
            if problem is None:
                for item in run["items"]:
                    if self._stop.is_set():
                        break
                    await self._one(run, item)
        except Exception as err:
            _LOGGER.exception("Updates stopped")
            problem = f"Something went wrong: {_reason(err)}."
        await self._finish(run, problem)

    async def _back_up(self, run: dict[str, Any]) -> str | None:
        """Make one backup for all. Returns what went wrong."""
        hass, items = self._hass, run["items"]
        state = hass.states.get(items[0]["entity_id"])
        if len(items) == 1 and state.attributes.get("supported_features", 0) & CAN_BACK_UP:
            run["own_backup"] = True  # this update makes its own
            return None
        task = _loose(hass, async_back_up(hass), "ai_mechanic backup for updates")
        await self._wait(task, BACKUP_SLOW)
        if not task.done() and not self._stop.is_set():
            await self._mechanic.async_tell(
                f"⏳ The backup before your updates is still running after {BACKUP_SLOW // 60} "
                f"minutes.{_step(hass)} I'll wait a while longer. Say \"stop the updates\" if "
                "you don't want that."
            )
            await self._wait(task, BACKUP_WITHIN)
        if not task.done():
            return "I stopped waiting for the backup." if self._stop.is_set() else (
                f"The backup didn't finish.{_step(hass)} {STUCK}"
            )
        return str(err) if (err := task.exception()) else None

    async def _one(self, run: dict[str, Any], item: dict[str, Any]) -> None:
        hass, entity_id = self._hass, item["entity_id"]
        if problem := _problem(hass, hass.states.get(entity_id)):
            # Something else may have installed it in the meantime.
            item.update(state="skipped", reason=problem)
            return
        item["state"] = "running"
        run.update(
            entity_id=entity_id, name=item["name"], step="install", step_since=time.time()
        )
        await self._mechanic.async_save()
        data: dict[str, Any] = {"entity_id": entity_id}
        if run.get("own_backup"):
            data["backup"] = True
        task = _loose(
            hass,
            hass.services.async_call("update", "install", data, blocking=True),
            "ai_mechanic install update",
        )
        await self._wait(task, INSTALL_WITHIN)
        if not task.done():
            item.update(
                state="slow",
                reason="stopped waiting" if self._stop.is_set()
                else f"not finished after {INSTALL_WITHIN // 60} minutes",
            )
        elif err := task.exception():
            item.update(state="failed", reason=_reason(err))
        else:
            item["state"] = "done" if await self._confirmed(entity_id) else "unsure"
        await self._mechanic.async_save()

    async def _confirmed(self, entity_id: str) -> bool:
        """Return whether Home Assistant no longer lists it as waiting."""
        for _ in range(CONFIRM):
            state = self._hass.states.get(entity_id)
            if state is None or state.state in (STATE_OFF, STATE_UNAVAILABLE):
                return True
            await asyncio.sleep(1)
        return False

    async def _finish(self, run: dict[str, Any], problem: str | None) -> None:
        self._mechanic.stored["updating"] = None
        await self._mechanic.async_save()
        await self._mechanic.async_tell(self._summary(run["items"], problem))

    def _summary(self, items: list[dict[str, Any]], problem: str | None) -> str:
        def those(*states: str) -> list[dict[str, Any]]:
            return [i for i in items if i["state"] in states]

        done, lines = those("done"), []
        if len(items) == 1 and done:
            lines.append(f"✅ {done[0]['name']} is updated.")
        elif done:
            lines.append(f"✅ {len(done)} of {len(items)} updates are installed.")
        if problem:
            lines.append(f"❌ {problem}")
        lines += [f"❌ {i['name']} failed: {i['reason']}" for i in those("failed")]
        lines += [
            f"⏳ {i['name']}: {i['reason']}. It may still finish by itself." for i in those("slow")
        ]
        lines += [
            f"⚠️ {i['name']} gave no error, but Home Assistant still lists it as waiting."
            for i in those("unsure")
        ]
        lines += [f"➖ {i['name']}: {i['reason']}" for i in those("skipped")]
        if left := those("waiting"):
            names = ", ".join(i["name"] for i in left[:5])
            more = f" and {len(left) - 5} more" if len(left) > 5 else ""
            lines.append(f"Not installed: {names}{more}.")
        if (done or those("unsure")) and needs_restart(self._hass):
            lines.append('Home Assistant needs a restart to use them. Say "restart".')
        return "\n".join(lines)

    async def async_after_restart(self) -> None:
        """Home Assistant or this integration restarted during the updates."""
        if not (run := self._run):
            return
        items = run.get("items") or [
            {"entity_id": run["entity_id"], "name": run["name"], "state": "running"}
        ]
        for item in items:
            if item["state"] == "running":
                state = self._hass.states.get(item["entity_id"])
                good = state is not None and state.state == STATE_OFF
                item.update(
                    state="done" if good else "slow", reason="I couldn't see whether it finished"
                )
        cut = "The updates were cut off by a restart." if any(
            i["state"] == "waiting" for i in items
        ) else None
        await self._finish({"items": items}, cut)
