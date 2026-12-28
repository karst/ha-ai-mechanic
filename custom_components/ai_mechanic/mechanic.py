"""Schedules scans, sends reports and remembers what was already said."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
import logging
import re
import time
from typing import Any

from aiohttp import ClientError, web

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EVENT_HOMEASSISTANT_STARTED,
    EVENT_HOMEASSISTANT_STOP,
    STATE_OFF,
)
from homeassistant.config import async_check_ha_config_file
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from . import dashboards, fixes, voice, yaml_files
from .changelog import changes_since
from .const import (
    CLAUDE_SILENT_AFTER,
    CONF_AUTO_FIX,
    CONF_AUTO_UPDATE,
    CONF_BATTERY,
    CONF_BOT_TOKEN,
    CONF_CHAT_ID,
    CONF_DAILY,
    CONF_SCAN_TIME,
    DEFAULT_BATTERY,
    DEFAULT_SCAN_TIME,
    DOMAIN,
    MAX_LINES,
    MAX_MESSAGES_PER_HOUR,
    OUT_OF_SYNC_AFTER,
    TESTED_COMMIT_URL,
    VERSION,
)
from .container_control import ComposeJobs
from .discovery import async_new_devices
from .hot_reload import async_hot_reload
from .installer import Checked
from .memory import add_event, make_note, recall
from .requests import add_request
from .scanner import (
    IGNORABLE,
    Problem,
    active_rules,
    any_offline,
    async_scan,
    describe_rule,
    find_urgent,
    is_own_update,
    problem_ignored,
)
from .switching import async_finish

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


REPORT_EXPECTED_WITHIN = 720  # it reports every 5 minutes
CATCH_UP_AFTER = 90
LINUX_UPDATES_WITHIN = 900
FRESH_WITHIN = 480  # it waits for the answer, at most 5 minutes
NOT_IN_BACKGROUND = (
    "Claude is probably running in a window that was opened by hand. Someone has to "
    "type /exit there, and then run on the Linux machine: "
    "cd ~/ha-ai-mechanic && git pull && linux/update.sh && "
    "systemctl --user enable --now ai-mechanic.service ai-mechanic-heartbeat.timer "
    "ai-mechanic-refresh.timer ai-mechanic-update.timer ai-mechanic-jobs.timer"
)


def parse_version(value: Any) -> tuple[int, ...] | None:
    """Return a version such as 0.9.0 as numbers."""
    if isinstance(value, str) and re.fullmatch(r"\d{1,4}(\.\d{1,4}){2}", value):
        return tuple(int(part) for part in value.split("."))
    return None


def _things(count: int) -> str:
    return "1 thing" if count == 1 else f"{count} things"


class Mechanic:
    """The running integration."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize."""
        self.hass = hass
        self.entry = entry
        self.handle: Callable[[str, web.Request], Awaitable[web.Response]]
        self.experiments = dashboards.Experiments(hass)
        self.jobs = ComposeJobs(self)
        self.problems: list[Problem] = []
        self.last_scan: datetime | None = None
        self.listeners: list[Callable[[], None]] = []
        self._store: Store[dict[str, Any]] = Store(hass, 1, DOMAIN, private=True)
        self._data: dict[str, Any] = {}
        self._lock = asyncio.Lock()
        self._heard_claude = time.monotonic()
        self._claude_silent = False
        self._message_times: deque[float] = deque()
        self._installed: str | None = None
        self._update_failed: str | None = None
        self._updating_self = False
        self._started = time.monotonic()
        self._last_beat: float | None = None
        self._linux_update: str | None = None  # None, "asked" or "sent"
        self._linux_asked: float | None = None
        self._pulled_for: str | None = None
        self._out_of_sync_since: float | None = None
        self._out_of_sync_told = False
        self.installing = False  # a custom integration
        self._fresh_since: float | None = None
        self.switching = False  # a test of a device
        self.checked: Checked | None = None

    def option(self, key: str, default: Any) -> Any:
        """Return a setting."""
        return self.entry.options.get(key, default)

    async def async_start(self) -> None:
        """Load memory and start the timers."""
        stored = await self._store.async_load()
        self._data = {
            "known": {},
            "numbers": [],
            "seen_claude": False,
            "undo": None,
            "updating": None,
            "ignored": [],
            "restarting": False,
            "requests": [],
            "claude_version": None,
            "job": None,
            "note": None,
            "events": [],
            "told_devices": {},
            "chat_tools": None,
            "switch_back": None,
            **(stored or {}),
        }
        # Someone who has just installed this doesn't need the history.
        self._data.setdefault("told_version", None if stored else VERSION)
        try:
            await self.experiments.async_start()
        except HomeAssistantError as err:
            _LOGGER.warning("The Experiments dashboard isn't available: %s", err)
        self.entry.async_on_unload(self.experiments.stop)
        self.entry.async_on_unload(self.jobs.stop)
        self.entry.async_on_unload(
            self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STOP, self.jobs.stop
            )
        )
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
        if self.option(CONF_AUTO_UPDATE, True):
            self.entry.async_on_unload(
                async_track_time_interval(
                    self.hass, self._update_self, timedelta(minutes=30)
                )
            )
        if entity_id := self._data["switch_back"]:
            self.entry.async_create_background_task(
                self.hass,
                async_finish(self.hass, self, entity_id),
                "ai_mechanic finish test",
            )
        if self._data["restarting"] and not self.hass.is_running:
            self.entry.async_on_unload(
                self.hass.bus.async_listen_once(
                    EVENT_HOMEASSISTANT_STARTED, self._back
                )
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

    @property
    def stored(self) -> dict[str, Any]:
        """Return what is remembered. Call async_save after a change."""
        return self._data

    async def async_switch_back(self, entity_id: str | None) -> None:
        """Store what still has to be switched on, or that nothing has to."""
        self._data["switch_back"] = entity_id
        await self._save()

    async def async_save(self) -> None:
        """Save what is remembered."""
        await self._save()

    async def _save(self) -> None:
        await self._store.async_save(self._data)

    async def async_remember(self, kind: str, text: str) -> None:
        """Remember something that Claude may need later."""
        add_event(self._data["events"], kind, text)
        await self._save()

    async def async_listed_tools(self, names: list[str]) -> None:
        """Claude has just looked up its tools, so it knows these."""
        if self._data["chat_tools"] != names:
            self._data["chat_tools"] = names
            await self._save()

    def unknown_tools(self, names: list[str]) -> list[str]:
        """Return the tools that Claude's running chat doesn't know yet."""
        known = self._data["chat_tools"]
        return [] if known is None else [n for n in names if n not in known]

    async def async_fresh_chat(self) -> str:
        """Let the Linux side start a new chat, after this answer."""
        await self.jobs.async_ask("fresh")
        self._fresh_since = time.monotonic()
        return (
            "The chat restarts a few seconds after your answer. Tell the user in one "
            "line, and do nothing else. Home Assistant sends a message when you're back."
        )

    async def async_chat_started(self) -> str:
        """Claude is starting: give it what it knew."""
        if self._fresh_since is not None:
            self._fresh_since = None
            self.entry.async_create_background_task(
                self.hass,
                self.async_tell("✅ I've started fresh, with my newest tools. What can I do?"),
                "ai_mechanic fresh chat",
            )
        return self.recall()

    async def async_note(self, text: str) -> str:
        """Keep Claude's note. It replaces the one before."""
        self._data["note"] = make_note(text)
        await self._save()
        return f"Saved:\n{self._data['note']['text']}"

    def recall(self) -> str:
        """Return what Claude knew before."""
        return recall(self._data["note"], self._data["events"])

    async def async_tell(self, text: str, kind: str = "message") -> None:
        """Send a message to Telegram, or show it in Home Assistant."""
        await self.async_remember(kind, text)
        token = self.entry.data.get(CONF_BOT_TOKEN)
        chat = self.entry.data.get(CONF_CHAT_ID)
        if token and chat and await async_send_telegram(self.hass, token, chat, text):
            return
        persistent_notification.async_create(self.hass, text, "AI Mechanic")

    async def async_automation_message(self, text: str) -> None:
        """Send a message for an automation. No AI is involved."""
        if not (text := text.strip()):
            return
        now = time.monotonic()
        times = self._message_times
        while times and now - times[0] > 3600:
            times.popleft()
        if len(times) >= MAX_MESSAGES_PER_HOUR:
            _LOGGER.warning("Too many messages from automations, this one was skipped")
            return
        times.append(now)
        if len(times) == MAX_MESSAGES_PER_HOUR:
            text += (
                "\n⚠️ That's 20 messages from automations within an hour, so I'll "
                "skip some now. One of them may trigger too often."
            )
        await self.async_tell(text, "automation")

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
            active_rules(self.hass, self._data["ignored"]),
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
            news = changes_since(self._data["told_version"])
            self._data["told_version"] = VERSION
            devices = await async_new_devices(self.hass, self._data["told_devices"])
            if new or fixed or done or devices or news:
                parts = []
                if new:
                    self._number(new)
                    parts.append(format_list(new, f"{_things(len(new))} today"))
                parts += [f"✅ {line}" for line in done]
                parts += [f"✅ Solved: {title}" for title in fixed]
                if devices:
                    parts.append(devices)
                if news:
                    parts.append("🆕 New in AI Mechanic:")
                    parts += [f"• {line}" for line in news[:MAX_LINES]]
                    if (more := len(news) - MAX_LINES) > 0:
                        parts.append(f'…and {more} more. Ask me "what\'s new?"')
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
        rules = active_rules(self.hass, self._data["ignored"])
        fixed = [
            k["title"]
            for i, k in known.items()
            if i not in current
            and k["tell"]
            and not problem_ignored(rules, k.get("kind", ""), k["title"])
            # Some of a group can be ignored now, or be listed one by one.
            and not (
                k.get("kind") == "devices_offline"
                and any_offline(self.hass, k["members"])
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
        if (
            self._fresh_since is not None
            and time.monotonic() - self._fresh_since > FRESH_WITHIN
        ):
            self._fresh_since = None
            messages.append(f"⚠️ I couldn't start a fresh chat. {NOT_IN_BACKGROUND}")
        if (
            self._linux_asked is not None
            and time.monotonic() - self._linux_asked > LINUX_UPDATES_WITHIN
        ):
            self._linux_update = self._linux_asked = None
            messages.append(
                f"⚠️ My Linux side didn't update, it's still on {self.claude_version}. "
                "Run this there to see why:\nsystemctl --user start ai-mechanic-update; "
                "journalctl --user -u ai-mechanic-update -u ai-mechanic-heartbeat -n 20 --no-pager"
            )
        if late := await self.jobs.async_check_late():
            messages.append(late)
        for message in messages:
            await self.async_tell(message)

    @property
    def claude_version(self) -> str | None:
        """Return the last version that Claude's side reported."""
        return self._data["claude_version"]

    def _reports(self) -> bool:
        """Return whether Claude's side has reported recently."""
        return (
            self._last_beat is not None
            and time.monotonic() - self._last_beat < REPORT_EXPECTED_WITHIN
        )

    @property
    def claude_status(self) -> str:
        """Say which version Claude's side has, and how sure that is."""
        if self._reports():
            return self.claude_version or "older than 0.9.0"
        last = f"last known version {self.claude_version}"
        if time.monotonic() - self._started < REPORT_EXPECTED_WITHIN:
            return (
                f"not known yet ({last if self.claude_version else 'none known'}). It "
                "reports every 5 minutes and hasn't since I started. That doesn't "
                "mean it's old: check again in a few minutes"
            )
        return (
            f"doesn't report ({last if self.claude_version else 'none known'}). "
            f"{NOT_IN_BACKGROUND}"
        )

    async def async_update_everything(self) -> str:
        """Update both halves now. The result comes as a message."""
        if self._updating_self or self.installing or self._data["updating"]:
            raise fixes.FixError("Something is being installed already. Try again later.")
        # Not tied to this entry, because the update reloads it.
        self.hass.async_create_background_task(
            self._update_everything(), "ai_mechanic update everything"
        )
        return (
            "Started. It looks for a newer version, and updates Home Assistant's half "
            "first and then the Linux side. Home Assistant sends the result. The chat "
            "may restart, so save an open task with save_note, answer in one line and stop."
        )

    async def _update_everything(self) -> None:
        result = await self._update_self(dt_util.utcnow())
        # After an update, the running Mechanic is another one, with newer code.
        mechanic = self.hass.data.get(DOMAIN, self)
        if result == "offline":
            await mechanic.async_tell("⚠️ GitHub can't be reached right now. Try again later.")
        elif result == "unavailable":
            await mechanic.async_tell(
                "⚠️ Home Assistant's half can't be updated now, because the Marketplace isn't ready."
            )
        if finish := getattr(mechanic, "async_update_rest", None):
            await finish(result == "newest")

    async def async_update_rest(self, nothing_new: bool) -> None:
        """Bring the Linux side and the chat up to date with this half."""
        if self.claude_version == VERSION:
            if self.unknown_tools_now():
                await self._catch_up(0)
            elif nothing_new:
                await self.async_tell(f"✅ Both my halves have the newest version, {VERSION}.")
            return
        self._linux_asked = time.monotonic()
        self._linux_update = "asked"  # with the next report, if it can't be done at once
        try:
            await self.jobs.async_wait_ready()
            await self.jobs.async_ask("update_self")
        except fixes.FixError:
            if not self._reports() and time.monotonic() - self._started > REPORT_EXPECTED_WITHIN:
                self._linux_update = self._linux_asked = None
                await self.async_tell(f"⚠️ I can't reach my Linux side. {NOT_IN_BACKGROUND}")
            return
        if self._linux_update == "asked":
            self._linux_update = "sent"

    def unknown_tools_now(self) -> list[str]:
        """Return the tools of this version that the running chat doesn't know."""
        from .mcp import TOOL_NAMES  # noqa: PLC0415 - mcp needs this file too

        return self.unknown_tools(TOOL_NAMES)

    async def _catch_up(self, after: float) -> None:
        """Start a fresh chat if the running one is older than this version."""
        await asyncio.sleep(after)
        if self._fresh_since is not None or not self.unknown_tools_now():
            return
        try:
            await self.jobs.async_wait_ready()
            await self.async_fresh_chat()
        except fixes.FixError as err:
            _LOGGER.debug("No fresh chat: %s", err)

    async def async_heartbeat(self, body: dict[str, Any]) -> bool:
        """Claude's machine says it's alive, and which version it has.

        Returns whether it should update right now.
        """
        self._last_beat = time.monotonic()
        self._heard_claude = time.monotonic()
        if not self._data["seen_claude"]:
            self._data["seen_claude"] = True
            await self._save()
        if self._claude_silent:
            self._claude_silent = False
            await self.async_tell("✅ Claude is back.")
        await self._compare_versions(body)
        if self.claude_version == VERSION:
            if self._linux_update:
                self._linux_update = self._linux_asked = None
                await self.async_tell(f"✅ My Linux side is on {VERSION} too.")
                # Its update restarts the chat. This is for when it was up to date.
                self.entry.async_create_background_task(
                    self.hass, self._catch_up(CATCH_UP_AFTER), "ai_mechanic catch up"
                )
            return False
        if self._linux_update == "asked":
            self._linux_update = "sent"
            return True
        return False

    async def _compare_versions(self, body: dict[str, Any]) -> None:
        """Update right away if Claude's side is ahead.

        The answer to the heartbeat holds our version, so that Claude's side
        does the same when it is behind. Neither side can tell the other what
        to install: both only take the tested version from GitHub.
        """
        theirs = parse_version(body.get("version"))
        version = body["version"] if theirs else None
        if version != self._data["claude_version"]:
            self._data["claude_version"] = version
            await self._save()
        ours = parse_version(VERSION)
        if theirs == ours:
            self._out_of_sync_since = None
            self._out_of_sync_told = False
            return
        we_are_behind = theirs is not None and theirs > ours
        if we_are_behind and not self.option(CONF_AUTO_UPDATE, True):
            return
        if not we_are_behind and body.get("auto_update") is False:
            return
        if we_are_behind and self._pulled_for != self.claude_version:
            self._pulled_for = self.claude_version
            # Not tied to this entry, because the update reloads it.
            self.hass.async_create_background_task(
                self._update_self(dt_util.utcnow()), "ai_mechanic update itself"
            )

        now = time.monotonic()
        if self._out_of_sync_since is None:
            self._out_of_sync_since = now
        elif (
            now - self._out_of_sync_since > OUT_OF_SYNC_AFTER
            and not self._out_of_sync_told
        ):
            self._out_of_sync_told = True
            if not we_are_behind:
                what = (
                    "my Linux side is behind. Run this there:\n"
                    "cd ~/ha-ai-mechanic && git pull && linux/update.sh"
                )
            elif self._installed:
                what = 'Home Assistant still needs a restart. Say "restart".'
            else:
                what = (
                    "Home Assistant is behind. Update AI Mechanic in the "
                    "Marketplace and restart."
                )
            await self.async_tell(f"⚠️ My two halves have different versions: {what}")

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

    async def async_ignore(
        self, what: str, text: str, entity_id: str | None = None, state: str | None = None
    ) -> str:
        """Stop reporting something, always or while an entity has a state."""
        text = text.strip()
        if what != "any" and what not in IGNORABLE:
            raise fixes.FixError("That kind of problem can't be ignored.")
        if len(text) < 3:
            raise fixes.FixError("Use at least three letters of the name.")
        rule = {"what": what, "text": text}
        if entity_id or state:
            state = (state or "").strip()
            if not entity_id or not state or len(state) > 60:
                raise fixes.FixError("A condition needs both an entity and its state.")
            if self.hass.states.get(entity_id) is None:
                raise fixes.FixError(f"{entity_id} doesn't exist. Use find_entities.")
            if rule in self.ignored:
                number = self.ignored.index(rule) + 1
                raise fixes.FixError(
                    f"That is ignored always, as number {number}. Use unignore first."
                )
            rule |= {"entity_id": entity_id, "state": state}
        if rule not in self.ignored:
            self.ignored.append(rule)
            await self._save()
        async with self._lock:
            await self._scan()
        return f"Ignored from now on: {describe_rule(self.hass, rule)}."

    async def async_unignore(self, number: int) -> str:
        """Report something again."""
        if not 1 <= number <= len(self.ignored):
            raise fixes.FixError("There is no such number on the ignore list.")
        rule = self.ignored.pop(number - 1)
        await self._save()
        return f"Reported again: {describe_rule(self.hass, rule)}."

    @property
    def requests(self) -> list[dict[str, str]]:
        """Return the requests for new abilities, newest last."""
        return self._data["requests"]

    async def async_save_request(self, request: dict[str, str]) -> None:
        """Keep a request, so the user can ask for it again."""
        add_request(self.requests, request)
        await self._save()

    async def async_changed(self, undo: dict[str, Any] | None) -> None:
        """Save how to undo a change."""
        self._data["undo"] = undo
        await self._save()

    async def async_undo(self) -> str:
        """Undo the last change to an automation, dashboard or file."""
        if not (saved := self._data["undo"]):
            raise fixes.FixError("There is nothing to undo.")
        if saved.get("kind") == "card":
            await dashboards.async_unpublish(self.hass, saved)
            await self.async_changed(None)
            return "That dashboard is back to how it was before the card."
        if saved.get("kind") == "voice":
            text = await voice.async_undo(self.hass, saved)
            await self.async_changed(None)
            return text
        if saved.get("kind") == "dashboard":
            await dashboards.async_uncreate(self.hass, saved)
            await self.async_changed(None)
            return "The new dashboard is gone again."
        if saved.get("kind") == "compose":
            text = await self.jobs.async_undo(saved)
            await self.async_changed(None)
            return text
        if saved.get("kind") == "yaml":
            text = await yaml_files.async_undo(self.hass, saved)
            await self.async_changed(None)
            return text
        if saved.get("kind") == "automation":
            await fixes._remove(self.hass, saved["id"])  # noqa: SLF001
            await self.async_changed(None)
            return "The new automation is gone again."
        await fixes.undo(self.hass, saved)
        await self.async_changed(None)
        return "The previous version is back."

    async def async_begin_update(self, entity_id: str) -> str:
        """Install an update in the background."""
        fixes.check_update(self.hass, entity_id)
        if self._data["updating"] or self.installing:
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

    async def _update_self(self, _now: datetime) -> str:
        """Install the newest tested version, one attempt at a time."""
        if self._updating_self:
            return "busy"
        self._updating_self = True
        try:
            return await self._install_newest()
        finally:
            self._updating_self = False

    async def _install_newest(self) -> str:
        entity = next(
            (s for s in self.hass.states.async_all("update") if is_own_update(s)), None
        )
        if (
            not self.hass.is_running
            or self._data["updating"]
            or self.installing
            or self.switching
            or entity is None
            or entity.state == "unavailable"
        ):
            return "unavailable"
        try:
            async with asyncio.timeout(20):
                response = await async_get_clientsession(self.hass).get(
                    TESTED_COMMIT_URL,
                    headers={"Accept": "application/vnd.github.sha"},
                )
                commit = (await response.text()).strip()
        except (ClientError, TimeoutError):
            return "offline"
        if response.status != 200 or not re.fullmatch(r"[0-9a-f]{40}", commit):
            return "offline"
        version = commit[:7]
        if version in (
            str(entity.attributes.get("installed_version"))[:7],
            self._installed,
        ):
            return "newest"
        try:
            await self.hass.services.async_call(
                "update",
                "install",
                {"entity_id": entity.entity_id, "version": version},
                blocking=True,
            )
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("AI Mechanic couldn't update itself: %s", err)
            if self._update_failed != version:
                self._update_failed = version
                await self.async_tell(
                    "⚠️ AI Mechanic couldn't update itself. I'll keep trying. "
                    "You can also update it in the Marketplace."
                )
            return "failed"
        first = self._installed is None
        self._installed = version
        async with self._lock:  # let a running scan finish
            switched = await async_hot_reload(self.hass, self.entry)
        # After a reload, the running Mechanic is another one than this.
        mechanic = self.hass.data.get(DOMAIN, self)
        if switched:
            await mechanic.async_tell("⬆️ I updated myself. No restart needed.")
            return "installed"
        mechanic._installed = version  # noqa: SLF001
        if first:
            await mechanic.async_tell(
                "⬆️ A new version of AI Mechanic is installed. Home Assistant needs "
                'a restart to use it. Say "restart" when it suits you.'
            )
        return "restart"

    async def async_restart(self) -> str:
        """Restart Home Assistant if its configuration is valid."""
        if self.switching:
            raise fixes.FixError("A test is still running. Try again in a moment.")
        if self._data["updating"] or self.installing:
            raise fixes.FixError("An update is still running. Try again when it's done.")
        if errors := await async_check_ha_config_file(self.hass):
            raise fixes.FixError(
                f"Not restarted, because the configuration has a mistake: {errors}"
            )
        self._data["restarting"] = True
        await self._save()

        async def _restart(_now: datetime) -> None:
            await self.hass.services.async_call("homeassistant", "restart")

        async_call_later(self.hass, 5, _restart)  # so this answer still arrives
        return "Restarting now. Home Assistant sends a message when it's back."

    async def _back(self, _event: Any) -> None:
        self._data["restarting"] = False
        await self._save()
        await self.async_tell("✅ Home Assistant is running again.")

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
