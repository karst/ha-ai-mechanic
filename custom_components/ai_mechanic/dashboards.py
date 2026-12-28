"""Cards made by Claude: first in an Experiments dashboard, then anywhere."""

from __future__ import annotations

from copy import deepcopy
import inspect
import json
import re
from typing import Any

from homeassistant.components import frontend
from homeassistant.components.lovelace.const import (
    LOVELACE_DATA,
    MODE_STORAGE,
    ConfigNotFound,
)
from homeassistant.components.lovelace.dashboard import LovelaceConfig, LovelaceStorage
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.network import NoURLAvailableError, get_url
from homeassistant.util import slugify

from .const import PROTECTED_DOMAINS
from .fixes import FORBIDDEN, PROTECTED, FixError

URL_PATH = "ai-experiments"
TITLE = "Experiments"
ICON = "mdi:flask-outline"
DEFAULT = "default"
MAX_EXPERIMENTS = 20
MAX_SIZE = 20_000
MAX_VIEW_SIZE = 30_000
ENTITY_ID = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
ENTITY_KEYS = {"entity", "entities", "entity_id", "camera_image"}
PRIVATE_DOMAINS = {"person", "device_tracker", *PROTECTED_DOMAINS}

type Json = dict[str, Any]


def _dashboards(hass: HomeAssistant) -> dict[str | None, LovelaceConfig]:
    if (data := hass.data.get(LOVELACE_DATA)) is None:
        raise FixError("Dashboards aren't available right now.")
    return data.dashboards


# The Experiments dashboard


class Experiments:
    """The dashboard where cards can be tried out.

    The dashboard itself is the only place where cards are stored, so changes
    made in the Home Assistant editor are kept when a card is published.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        """Initialize."""
        self._hass = hass
        self._board: LovelaceStorage | None = None

    async def async_start(self) -> None:
        """Show the dashboard if it has been used before."""
        if self._hass.data.get(LOVELACE_DATA) is None:
            return
        board = self._make()
        try:
            await board.async_load(False)
        except ConfigNotFound:
            return
        self._show(board)

    def _make(self) -> LovelaceStorage:
        return LovelaceStorage(
            self._hass,
            {
                "id": "ai_mechanic_experiments",
                "url_path": URL_PATH,
                "title": TITLE,
                "icon": ICON,
                "mode": MODE_STORAGE,
                "require_admin": True,
                "show_in_sidebar": True,
            },
        )

    def _show(self, board: LovelaceStorage) -> None:
        dashboards = _dashboards(self._hass)
        if URL_PATH in dashboards or frontend.async_panel_exists(self._hass, URL_PATH):
            raise FixError(f"You already have another dashboard at /{URL_PATH}.")
        dashboards[URL_PATH] = board
        frontend.async_register_built_in_panel(
            self._hass,
            "lovelace",
            sidebar_title=TITLE,
            sidebar_icon=ICON,
            frontend_url_path=URL_PATH,
            config={"mode": MODE_STORAGE},
            require_admin=True,
        )
        self._board = board

    def stop(self) -> None:
        """Hide the dashboard. The cards stay stored."""
        if self._board is None:
            return
        self._board = None
        if (data := self._hass.data.get(LOVELACE_DATA)) is not None:
            data.dashboards.pop(URL_PATH, None)
        frontend.async_remove_panel(self._hass, URL_PATH, warn_if_unknown=False)

    async def _load(self) -> Json:
        if self._board is None:
            return {"views": [{"title": TITLE, "type": "sections", "sections": []}]}
        config = deepcopy(await self._board.async_load(False))
        if not _is_experiments(config):
            raise FixError(
                "The Experiments dashboard was changed too much to use. "
                "Its first view has to be of the type Sections."
            )
        return config

    async def _save(self, config: Json) -> None:
        for number, section in enumerate(_sections(config), 1):
            heading = section["cards"][0]
            heading["heading"] = f"{number}. {_title(section)}"
        if self._board is None:
            self._show(self._make())
        assert self._board
        await self._board.async_save(config)

    async def async_list(self) -> list[Json]:
        """Return the experiments."""
        return [
            {"number": n, "title": _title(s), "card": _card(s)}
            for n, s in enumerate(_sections(await self._load()), 1)
        ]

    async def async_get(self, number: int) -> Json:
        """Return the card of one experiment, as it is in the dashboard now."""
        return _card(_pick(_sections(await self._load()), number))

    async def async_try(self, title: str, card: Json, replace: int | None) -> str:
        """Put a card in the dashboard."""
        check_card(self._hass, card)
        title = " ".join(title.split())[:60] or "Card"
        config = await self._load()
        sections = _sections(config)
        cards = [{"type": "heading", "heading": title}, card]
        if replace is not None:
            _pick(sections, replace)["cards"] = cards
            number = replace
        else:
            if len(sections) >= MAX_EXPERIMENTS:
                raise FixError("There are 20 experiments already. Remove some first.")
            config["views"][0]["sections"].append({"type": "grid", "cards": cards})
            number = len(sections) + 1
        await self._save(config)
        where = f"the {TITLE} dashboard in the sidebar"
        try:
            url = get_url(self._hass, prefer_external=False)
            where += f", {url}/{URL_PATH}"
        except NoURLAvailableError:
            pass
        text = f"Card {number} is in {where}."
        if "custom:" in json.dumps(card):
            text += " It uses a custom card, which only shows if that is installed."
        return text

    async def async_remove(self, number: int) -> str:
        """Remove an experiment."""
        config = await self._load()
        section = _pick(_sections(config), number)
        title = _title(section)
        config["views"][0]["sections"] = [
            s for s in config["views"][0]["sections"] if s is not section
        ]
        await self._save(config)
        return f"Removed the experiment '{title}'. The others may have new numbers."


def _is_experiments(config: Json) -> bool:
    views = config.get("views")
    return bool(
        views
        and isinstance(views[0], dict)
        and isinstance(views[0].get("sections"), list)
    )


def _sections(config: Json) -> list[Json]:
    """Return the sections that hold an experiment: a heading and a card."""
    return [
        s
        for s in config["views"][0]["sections"]
        if len(cards := s.get("cards") or []) > 1 and cards[0].get("type") == "heading"
    ]


def _title(section: Json) -> str:
    return re.sub(r"^\d+\. ", "", str(section["cards"][0].get("heading") or "Card"))


def _card(section: Json) -> Json:
    cards = section["cards"][1:]
    if len(cards) == 1:
        return deepcopy(cards[0])
    return {"type": "vertical-stack", "cards": deepcopy(cards)}


def _pick(sections: list[Json], number: int) -> Json:
    if not 1 <= number <= len(sections):
        raise FixError("There is no experiment with that number.")
    return sections[number - 1]


# Checks


def _entities(value: Any, inside: bool = False) -> set[str]:
    if isinstance(value, dict):
        return {
            e for k, v in value.items() for e in _entities(v, k in ENTITY_KEYS)
        }
    if isinstance(value, list):
        return {e for v in value for e in _entities(v, inside)}
    if inside and isinstance(value, str) and ENTITY_ID.fullmatch(value):
        return {value}
    return set()


def _types(value: Any) -> set[str]:
    if isinstance(value, dict):
        own = {str(value["type"])} if "type" in value else set()
        return own.union(*(_types(v) for v in value.values()))
    if isinstance(value, list):
        return set().union(*(_types(v) for v in value))
    return set()


def check_card(hass: HomeAssistant, card: Any) -> None:
    """Refuse cards that can't work or could do harm."""
    if not isinstance(card, dict) or not isinstance(card.get("type"), str):
        raise FixError("A card needs a type.")
    text = json.dumps(card, ensure_ascii=False)
    if len(text) > MAX_SIZE:
        raise FixError("That card is too big.")
    if PROTECTED.search(text) or "alarm-panel" in _types(card):
        raise FixError("Cards with locks or alarms are off limits.")
    if FORBIDDEN.search(text):
        raise FixError("This card uses a system-level action, which is off limits.")
    # Could send information about the home to someone else's server.
    if re.search(r"(?:https?:)?//|\bwww\.", text, re.I) or _types(card) & {
        "iframe",
        "webpage",
    }:
        raise FixError("Cards can't load anything from another website.")
    if missing := sorted(e for e in _entities(card) if hass.states.get(e) is None):
        raise FixError(f"These don't exist: {', '.join(missing)}. Use find_entities.")


# Other dashboards


async def _describe(key: str | None, board: LovelaceConfig) -> Json:
    info: Json = {
        "dashboard": key or DEFAULT,
        "title": (board.config or {}).get("title") or "Overview",
    }
    if board.mode != MODE_STORAGE:
        return {**info, "why_not": "It is written in YAML, so it's edited by hand."}
    try:
        config = await board.async_load(False)
    except ConfigNotFound:
        return {
            **info,
            "why_not": "Home Assistant fills it automatically. "
            "Choose Edit dashboard > Take control there first.",
        }
    if "views" not in config:
        return {**info, "why_not": "Home Assistant fills it automatically."}
    return {
        **info,
        "views": [
            {"view": n, "title": v.get("title") or v.get("path") or f"View {n}"}
            for n, v in enumerate(config["views"], 1)
            if _can_add(v)
        ],
    }


def _slots(view: Json) -> list[tuple[list[Json], int]]:
    """Return where each card of a view is, in the order they are shown."""
    holders = [*(view.get("sections") or []), view]
    return [
        (cards, index)
        for holder in holders
        if isinstance(cards := holder.get("cards"), list)
        for index in range(len(cards))
    ]


async def async_read_view(
    hass: HomeAssistant, dashboard: str, view_number: int, card: int | None
) -> Json:
    """Return the cards of a view, or one of them."""
    board = _find_board(hass, dashboard)
    try:
        views = (await board.async_load(False)).get("views") or []
    except ConfigNotFound:
        views = []
    if not 1 <= view_number <= len(views):
        raise FixError("There is no such view. Use list_dashboards.")
    view = views[view_number - 1]
    slots = _slots(view)
    if card is not None:
        if not 1 <= card <= len(slots):
            raise FixError("There is no card with that number in this view.")
        cards, index = slots[card - 1]
        return {"card": card, "config": cards[index]}
    found = [{"card": n, "config": c[i]} for n, (c, i) in enumerate(slots, 1)]
    if len(json.dumps(found, default=str)) > MAX_VIEW_SIZE:
        found = [
            {
                "card": f["card"],
                "type": f["config"].get("type"),
                "title": f["config"].get("title")
                or f["config"].get("name")
                or f["config"].get("heading")
                or f["config"].get("entity"),
            }
            for f in found
        ]
        return {"cards": found, "note": "Shortened. Ask for one card to see all of it."}
    return {"cards": found}


def _can_add(view: Json) -> bool:
    return "strategy" not in view and view.get("type") != "panel"


async def async_list_dashboards(hass: HomeAssistant) -> list[Json]:
    """Return the dashboards and views a card can go to."""
    boards = _dashboards(hass)
    found = [
        await _describe(key, board) for key, board in boards.items() if key != URL_PATH
    ]
    # Newer versions keep an unused, empty default next to the real one.
    if len(found) > 1:
        found = [f for f in found if f["dashboard"] != DEFAULT or "views" in f]
    return found


def _find_board(hass: HomeAssistant, dashboard: str) -> LovelaceConfig:
    key = None if dashboard == DEFAULT else dashboard
    board = _dashboards(hass).get(key)
    if board is None or key == URL_PATH:
        raise FixError("There is no such dashboard. Use list_dashboards.")
    return board


async def async_publish(
    hass: HomeAssistant,
    card: Json,
    dashboard: str,
    view_number: int,
    replace: int | None = None,
) -> Json:
    """Add or replace a card. Returns what is needed to undo it."""
    check_card(hass, card)
    board = _find_board(hass, dashboard)
    info = await _describe(None if dashboard == DEFAULT else dashboard, board)
    if "why_not" in info:
        raise FixError(info["why_not"])
    config = deepcopy(await board.async_load(False))
    views = config["views"]
    if not 1 <= view_number <= len(views) or not _can_add(views[view_number - 1]):
        raise FixError("A card can't be added to that view. Use list_dashboards.")
    view = views[view_number - 1]
    if replace is not None:
        slots = _slots(view)
        if not 1 <= replace <= len(slots):
            raise FixError("There is no card with that number in this view.")
        cards, index = slots[replace - 1]
        old = cards[index]
        if PROTECTED.search(json.dumps(old, ensure_ascii=False, default=str)):
            raise FixError("The current card has a lock or alarm, which is off limits.")
        cards[index] = card
        await board.async_save(config)
        return {"kind": "card", "dashboard": dashboard, "card": card, "old": old}
    if view.get("type") == "sections" or "sections" in view:
        view.setdefault("sections", []).append({"type": "grid", "cards": [card]})
    else:
        view.setdefault("cards", []).append(card)
    await board.async_save(config)
    return {"kind": "card", "dashboard": dashboard, "card": card}


async def async_unpublish(hass: HomeAssistant, saved: Json) -> None:
    """Undo async_publish, and leave everything else alone."""
    board = _find_board(hass, saved["dashboard"])
    config = deepcopy(await board.async_load(False))
    for view in reversed(config.get("views", [])):
        sections = view.get("sections") or []
        for holder in [*reversed(sections), view]:
            cards = holder.get("cards") or []
            for index in range(len(cards) - 1, -1, -1):
                if cards[index] != saved["card"]:
                    continue
                if "old" in saved:
                    cards[index] = saved["old"]
                    await board.async_save(config)
                    return
                cards.pop(index)
                if not cards and holder is not view:
                    view["sections"] = [s for s in sections if s is not holder]
                await board.async_save(config)
                return
    raise FixError("That card was changed or removed, so it was left alone.")


# New dashboards


def _collection(hass: HomeAssistant) -> Any:
    """Return Home Assistant's own list of dashboards.

    It is only reachable through the command that the settings page uses.
    """
    handler = hass.data.get("websocket_api", {}).get("lovelace/dashboards/create")
    owner = getattr(inspect.unwrap(handler[0]), "__self__", None) if handler else None
    if (collection := getattr(owner, "storage_collection", None)) is None:
        raise FixError(
            "I can't make dashboards in this version of Home Assistant. "
            "Do it in Settings > Dashboards."
        )
    return collection


async def async_create(hass: HomeAssistant, title: str, icon: str | None) -> Json:
    """Make a new dashboard with one empty view. Never touches another one."""
    boards = _dashboards(hass)
    title = " ".join(title.split())[:40]
    if not title or slugify(title) == "unknown":
        raise FixError("Give the dashboard a name.")
    icon = icon or "mdi:view-dashboard"
    if not re.fullmatch(r"[a-z0-9]+:[a-z0-9-]{1,60}", icon):
        raise FixError("An icon looks like mdi:broom.")
    if any(
        str((b.config or {}).get("title", "")).lower() == title.lower()
        for b in boards.values()
    ):
        raise FixError("There is already a dashboard with that name. Use list_dashboards.")
    base = f"dashboard-{slugify(title, separator='-')}"
    path, number = base, 1
    while path in boards or frontend.async_panel_exists(hass, path):
        number += 1
        path = f"{base}-{number}"
    collection = _collection(hass)
    item = await collection.async_create_item(
        {
            "url_path": path,
            "title": title,
            "icon": icon,
            "require_admin": False,
            "show_in_sidebar": True,
        }
    )
    config = {"views": [{"title": title, "type": "sections", "sections": []}]}
    try:
        await boards[path].async_save(config)
    except Exception as err:
        await collection.async_delete_item(item["id"])
        raise FixError("The dashboard couldn't be saved, so nothing was made.") from err
    return {"kind": "dashboard", "dashboard": path, "id": item["id"], "config": config}


async def async_uncreate(hass: HomeAssistant, saved: Json) -> None:
    """Undo async_create, but only while the dashboard is still empty."""
    board = _find_board(hass, saved["dashboard"])
    if await board.async_load(False) != saved["config"]:
        raise FixError("That dashboard isn't empty anymore, so it was left alone.")
    await _collection(hass).async_delete_item(saved["id"])


def find_entities(hass: HomeAssistant, query: str) -> list[Json]:
    """Find entities by name, ID or area."""
    words = query.lower().split()
    if not words:
        raise FixError("What should I look for?")
    entities, devices = er.async_get(hass), dr.async_get(hass)
    areas = ar.async_get(hass)
    found = []
    for state in hass.states.async_all():
        if state.domain in PRIVATE_DOMAINS:
            continue
        entity = entities.async_get(state.entity_id)
        area_id = entity and entity.area_id
        if entity and not area_id and entity.device_id:
            device = devices.async_get(entity.device_id)
            area_id = device and device.area_id
        area = areas.async_get_area(area_id) if area_id else None
        area_name = area.name if area else ""
        text = f"{state.entity_id} {state.name} {area_name}".lower()
        if not all(w in text for w in words):
            continue
        item = {"entity_id": state.entity_id, "name": state.name, "state": state.state}
        if unit := state.attributes.get("unit_of_measurement"):
            item["unit"] = unit
        if area_name:
            item["area"] = area_name
        found.append(item)
    return found[:40]
