"""Schedules scans, sends reports and remembers what was already said."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
import time
from typing import Any

from aiohttp import ClientError

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED, STATE_OFF
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import fixes
from .const import (
    CLAUDE_SILENT_AFTER,
    CONF_AUTO_FIX,
    CONF_BATTERY,
    CONF_BOT_TOKEN,
    CONF_CHAT_ID,
    CONF_DAILY,
    CONF_SCAN_TIME,
    DEFAULT_BATTERY,
    DEFAULT_SCAN_TIME,
    DOMAIN,
    MAX_LINES,
)
from .scanner import IGNORABLE, Problem, async_scan, find_urgent, problem_ignored

_LOGGER = logging.getLogger(__name__)


async def async_send_telegram(
    hass: HomeAssistant, token: str, chat_id: str, text: str
) -> bool:
    """Send a message. Never logs the token."""
    try:
        async with asyncio.timeout(20):
            response = await async_get_clientsession(hass).post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat_id, "text": text[:4000]},
            )
            if response.status == 200:
                return True
            _LOGGER.warning("Telegram refused the message (status %s)", response.status)
    except (ClientError, TimeoutError) as err:
        _LOGGER.warning("Telegram can't be reached (%s)", type(err).__name__)
    return False


def format_list(problems: list[Problem], heading: str) -> str:
    """Return a short numbered list."""
    lines = [heading]
    lines += [f"{n}. {p.line}" for n, p in enumerate(problems[:MAX_LINES], 1)]
    if (more := len(problems) - MAX_LINES) > 0:
        lines.append(f"…and {more} more. Ask me to see the rest.")
    return "\n".join(lines)


def _things(count: int) -> str:
    return "1 thing" if count == 1 else f"{count} things"


class Mechanic:
    """The running integration."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize."""
        self.hass = hass
        self.entry = entry
        self.problems: list[Problem] = []
        self.last_scan: datetime | None = None
        self.listeners: list[Callable[[], None]] = []
        self._store: Store[dict[str, Any]] = Store(hass, 1, DOMAIN, private=True)
        self._data: dict[str, Any] = {}
        self._lock = asyncio.Lock()
        self._heard_claude = time.monotonic()
        self._claude_silent = False

    def option(self, key: str, default: Any) -> Any:
        """Return a setting."""
        return self.entry.options.get(key, default)

    async def async_start(self) -> None:
        """Load memory and start the timers."""
        self._data = {
            "known": {},
            "numbers": [],
            "seen_claude": False,
            "undo": None,
            "updating": None,
            "ignored": [],
            **(await self._store.async_load() or {}),
        }
        if self.option(CONF_DAILY, True):
            at = dt_util.parse_time(self.option(CONF_SCAN_TIME, DEFAULT_SCAN_TIME))
            self.entry.async_on_unload(
                async_track_time_change(
                    self.hass, self._daily, at.hour, at.minute, at.second
                )
            )
        self.entry.async_on_unload(
            async_track_time_interval(self.hass, self._watch, timedelta(minutes=5))
        )
        if self._data["updating"]:
            if self.hass.is_running:
                self._check_update_later()
            else:
                self.entry.async_on_unload(
                    self.hass.bus.async_listen_once(
                        EVENT_HOMEASSISTANT_STARTED, self._check_update_later
                    )
                )

    async def _save(self) -> None:
        await self._store.async_save(self._data)

    async def async_tell(self, text: str) -> None:
        """Send a message to Telegram, or show it in Home Assistant."""
        token = self.entry.data.get(CONF_BOT_TOKEN)
        chat = self.entry.data.get(CONF_CHAT_ID)
        if token and chat and await async_send_telegram(self.hass, token, chat, text):
            return
        persistent_notification.async_create(self.hass, text, "AI Mechanic")

    # Scanning

    async def async_scan_now(self) -> list[Problem]:
        """Scan and return all current problems, numbered in this order."""
        async with self._lock:
            await self._scan()
            self._number(self.problems)
            await self._save()
        return self.problems

    async def _scan(self) -> None:
        self.problems = await async_scan(
            self.hass,
            int(self.option(CONF_BATTERY, DEFAULT_BATTERY)),
            self._data["ignored"],
        )
        self.last_scan = dt_util.utcnow()
        for listener in self.listeners:
            listener()

    def _number(self, problems: list[Problem]) -> None:
        self._data["numbers"] = [p.id for p in problems]

    async def _daily(self, _now: datetime) -> None:
        if not self.hass.is_running:
            return
        await self.async_report()

    async def async_report(self) -> str | None:
        """Scan, do small fixes and send what is new. Quiet if nothing is."""
        async with self._lock:
            await self._scan()
            done: list[str] = []
            if self.option(CONF_AUTO_FIX, True):
                tried = set()
                for problem in self.problems:
                    for entry_id in problem.details.get("stuck", []):
                        try:
                            done.append(
                                await fixes.reload_integration(self.hass, entry_id)
                            )
                            tried.add(problem.id)
                        except Exception as err:  # noqa: BLE001
                            _LOGGER.debug("Reload didn't help: %s", err)
                if done:
                    await self._scan()
                    # Already told as a finished fix, so not again as solved.
                    for pid in tried - {p.id for p in self.problems}:
                        self._data["known"].pop(pid, None)
            new, fixed = self._compare(self.problems)
            text = None
            if new or fixed or done:
                parts = []
                if new:
                    self._number(new)
                    parts.append(format_list(new, f"{_things(len(new))} today"))
                parts += [f"✅ {line}" for line in done]
                parts += [f"✅ Solved: {title}" for title in fixed]
                text = "\n".join(parts)
            await self._save()
        if text:
            await self.async_tell(text)
        return text

    def _compare(self, problems: list[Problem]) -> tuple[list[Problem], list[str]]:
        """Return new or worse problems, and the titles of solved ones."""
        known = self._data["known"]
        new = [
            p
            for p in problems
            if p.id not in known
            or p.severity < known[p.id]["severity"]
            or set(p.members) - set(known[p.id]["members"])
        ]
        current = {p.id for p in problems}
        fixed = [
            k["title"]
            for i, k in known.items()
            if i not in current
            and k["tell"]
            and not problem_ignored(
                self._data["ignored"], k.get("kind", ""), k["title"]
            )
        ]
        self._data["known"] = {p.id: self._remember(p) for p in problems}
        return new, fixed

    @staticmethod
    def _remember(p: Problem) -> dict[str, Any]:
        return {
            "kind": p.kind,
            "severity": p.severity,
            "members": p.members,
            "title": p.title,
            "tell": p.tell_when_fixed,
        }

    async def _watch(self, _now: datetime) -> None:
        """Look for urgent problems and check that Claude is still there."""
        if not self.hass.is_running:
            return
        messages = []
        async with self._lock:
            known = self._data["known"]
            urgent = {p.id: p for p in find_urgent(self.hass)}
            for pid, problem in urgent.items():
                if pid not in known:
                    known[pid] = self._remember(problem)
                    messages.append(problem.line)
            for pid in [
                k for k in known if k.startswith("safety:") and k not in urgent
            ]:
                state = self.hass.states.get(pid.split(":", 1)[1])
                if state is None or state.state != "unavailable":
                    messages.append(f"✅ Solved: {known.pop(pid)['title']}")
            if (
                self._data["seen_claude"]
                and not self._claude_silent
                and time.monotonic() - self._heard_claude > CLAUDE_SILENT_AFTER
            ):
                self._claude_silent = True
                messages.append(
                    "⚠️ Claude has stopped on your Linux machine. "
                    "Scans still work, but chatting and fixes don't."
                )
            if messages:
                await self._save()
        for message in messages:
            await self.async_tell(message)

    async def async_heartbeat(self) -> None:
        """Claude's machine says it's alive."""
        self._heard_claude = time.monotonic()
        if not self._data["seen_claude"]:
            self._data["seen_claude"] = True
            await self._save()
        if self._claude_silent:
            self._claude_silent = False
            await self.async_tell("✅ Claude is back.")

    # Used by Claude's tools

    def by_number(self, number: int) -> Problem:
        """Return the problem with this number in the last list."""
        numbers = self._data["numbers"]
        if not 1 <= number <= len(numbers):
            raise fixes.FixError("There is no problem with that number.")
        for problem in self.problems:
            if problem.id == numbers[number - 1]:
                return problem
        raise fixes.FixError("That problem is no longer there.")

    async def async_ensure_scanned(self) -> None:
        """Scan if needed, keeping the numbers from the last message."""
        async with self._lock:
            await self._scan()

    def listed(self) -> list[tuple[int, Problem]]:
        """Return the problems from the last message that still exist."""
        current = {p.id: p for p in self.problems}
        return [
            (n, current[i])
            for n, i in enumerate(self._data["numbers"], 1)
            if i in current
        ]

    @property
    def ignored(self) -> list[dict[str, str]]:
        """Return the ignore list."""
        return self._data["ignored"]

    async def async_ignore(self, what: str, text: str) -> str:
        """Stop reporting something."""
        text = text.strip()
        if what != "any" and what not in IGNORABLE:
            raise fixes.FixError("That kind of problem can't be ignored.")
        if len(text) < 3:
            raise fixes.FixError("Use at least three letters of the name.")
        rule = {"what": what, "text": text}
        if rule not in self.ignored:
            self.ignored.append(rule)
            await self._save()
        async with self._lock:
            await self._scan()
        return f"Ignored from now on: {what}, name contains '{text}'."

    async def async_unignore(self, number: int) -> str:
        """Report something again."""
        if not 1 <= number <= len(self.ignored):
            raise fixes.FixError("There is no such number on the ignore list.")
        rule = self.ignored.pop(number - 1)
        await self._save()
        return f"Reported again: {rule['what']}, name contains '{rule['text']}'."

    async def async_changed(self, undo: dict[str, Any] | None) -> None:
        """Save how to undo a change."""
        self._data["undo"] = undo
        await self._save()

    async def async_undo(self) -> str:
        """Undo the last automation change."""
        if not (saved := self._data["undo"]):
            raise fixes.FixError("There is nothing to undo.")
        await fixes.undo(self.hass, saved)
        await self.async_changed(None)
        return "The previous version is back."

    async def async_begin_update(self, entity_id: str) -> str:
        """Install an update in the background."""
        fixes.check_update(self.hass, entity_id)
        if self._data["updating"]:
            raise fixes.FixError("Another update is still running.")
        state = self.hass.states.get(entity_id)
        name = state.attributes.get("title") or state.name
        self._data["updating"] = {"entity_id": entity_id, "name": name}
        await self._save()
        self.entry.async_create_background_task(
            self.hass, self._update(entity_id, name), "ai_mechanic update"
        )
        return (
            f"Started: a backup, then the update for {name}. "
            "Home Assistant itself sends a message when it's done."
        )

    async def _update(self, entity_id: str, name: str) -> None:
        try:
            await fixes.install_update(self.hass, entity_id)
            message = f"✅ {name} is updated."
        except Exception as err:  # noqa: BLE001
            message = f"❌ The update for {name} failed: {err}"
        self._data["updating"] = None
        await self._save()
        await self.async_tell(message)

    @callback
    def _check_update_later(self, _event: Any = None) -> None:
        """An update restarted Home Assistant. Report how it went."""
        self.entry.async_on_unload(
            async_call_later(self.hass, 120, self._check_update)
        )

    async def _check_update(self, _now: datetime) -> None:
        if not (updating := self._data["updating"]):
            return
        self._data["updating"] = None
        await self._save()
        state = self.hass.states.get(updating["entity_id"])
        if state and state.state == STATE_OFF:
            await self.async_tell(f"✅ {updating['name']} is updated.")
        else:
            await self.async_tell(
                f"⚠️ I couldn't confirm the update for {updating['name']}. "
                "Check Settings in Home Assistant."
            )
