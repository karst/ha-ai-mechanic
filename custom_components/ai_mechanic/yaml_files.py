"""Careful edits to configuration.yaml and packages.

Files are changed as text, so comments and layout stay as they are. Home
Assistant checks the result, and a file that causes a problem is put back.
"""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path
import re
from typing import Any

import yaml

from homeassistant.core import HomeAssistant
from homeassistant.helpers.check_config import async_check_ha_config_file
from homeassistant.util.file import write_utf8_file_atomic

from .fixes import FORBIDDEN, PROTECTED, FixError

MAIN = "configuration.yaml"
AUTOMATIONS = "automations.yaml"
NEVER = {"secrets.yaml", "known_devices.yaml"}
ROOT_DOMAINS = {"scripts.yaml": "script", "scenes.yaml": "scene"}
BACKUPS = "ai_mechanic_backups"
KEEP_BACKUPS = 30
MAX_LINES = 500
HIDDEN = "<hidden>"

# Access, users, code that runs on the server or in the browser.
BLOCKED = {
    "ai_mechanic",
    "command_line",
    "frontend",
    "homeassistant",
    "http",
    "lock",
    "alarm_control_panel",
    "panel_custom",
    "panel_iframe",
    "pyscript",
    "python_script",
    "rest_command",
    "shell_command",
}
BLOCKED_PLATFORM = re.compile(r"platform: [\"']?(command_line|shell_command)\b")
SECRET_KEY = re.compile(
    r"^(\s*(?:- )?[\"']?\w*(?:password|passwd|passphrase|token|api_?key|secret|"
    r"private_key|access_key|credentials|webhook_id)\w*[\"']?\s*:\s*)(?!!secret\b)(\S.*)$",
    re.I,
)
URL_LOGIN = re.compile(r"(://)[^/\s:@]+:[^/\s@]+(@)")
PACKAGES = re.compile(r"^\s+packages:\s*!include_dir_\w+\s+[\"']?([\w./-]+)", re.M)
SLUG = re.compile(r"[a-z0-9]+(?:_[a-z0-9]+)*")


# Finding and reading files


def _root(hass: HomeAssistant) -> Path:
    return Path(hass.config.config_dir).resolve()


def _packages(root: Path) -> Path | None:
    try:
        found = PACKAGES.search((root / MAIN).read_text(encoding="utf-8"))
    except OSError:
        return None
    if not found:
        return None
    folder = (root / found[1]).resolve()
    return folder if folder != root and folder.is_relative_to(root) else None


def _files(root: Path) -> list[Path]:
    found = sorted(p for p in root.glob("*.yaml") if p.name not in NEVER)
    if packages := _packages(root):
        found += sorted(packages.rglob("*.yaml"))
    return [
        p
        for p in found
        if p.is_file()
        and p.resolve() == p  # no links to other places
        and p.name not in NEVER
        and not any(part.startswith(".") for part in p.relative_to(root).parts)
    ]


def _open(root: Path, name: str) -> Path:
    for path in _files(root):
        if str(path.relative_to(root)) == name.removeprefix("/config/").strip():
            return path
    raise FixError("There is no such file that I may open. Use list_yaml.")


def _read(path: Path) -> str:
    with path.open(encoding="utf-8", newline="") as file:
        return file.read()


def hide_secrets(text: str) -> str:
    """Hide passwords and keys that are written in the file itself."""
    lines = []
    block: int | None = None
    for line in text.splitlines():
        indent = len(line) - len(line.lstrip())
        if block is not None:
            if not line.strip() or indent > block:
                lines.append(" " * indent + HIDDEN if line.strip() else line)
                continue
            block = None
        if found := SECRET_KEY.match(line):
            if found[2][0] in "|>":
                block = indent
                lines.append(line)
            else:
                lines.append(found[1] + HIDDEN)
            continue
        lines.append(URL_LOGIN.sub(rf"\1{HIDDEN}\2", line))
    return "\n".join(lines)


def list_files(root: Path, search: str | None) -> dict[str, Any]:
    """Return the files, or the lines that contain a text."""
    files = _files(root)
    if not search:
        packages = _packages(root)
        return {
            "files": [str(p.relative_to(root)) for p in files],
            "packages_folder": str(packages.relative_to(root)) if packages else None,
        }
    found = []
    for path in files:
        for number, line in enumerate(hide_secrets(_read(path)).splitlines(), 1):
            if search.lower() in line.lower():
                name = str(path.relative_to(root))
                found.append({"file": name, "line": number, "text": line.strip()[:200]})
    return {"matches": found[:60], "total": len(found)}


def read_file(root: Path, name: str, start: int) -> str:
    """Return a file, without the passwords in it."""
    lines = hide_secrets(_read(_open(root, name))).splitlines()
    start = max(start, 1)
    part = lines[start - 1 : start - 1 + MAX_LINES]
    text = "\n".join(part)
    if (left := len(lines) - (start - 1 + len(part))) > 0:
        text += f"\n\n[{left} more lines. Read on with start_line {start + len(part)}.]"
    return text


# Checking a change


class _Loader(yaml.SafeLoader):
    """Reads YAML without following !secret and !include."""


_Loader.add_multi_constructor(
    "!", lambda loader, tag, node: f"!{tag} {getattr(node, 'value', '')}"
)


def _parse(path: Path, text: str) -> dict[str, Any]:
    try:
        data = yaml.load(text, Loader=_Loader)  # noqa: S506 - a SafeLoader
    except (yaml.YAMLError, ValueError) as err:
        raise FixError(f"That isn't valid YAML: {str(err)[:400]}") from err
    if domain := ROOT_DOMAINS.get(path.name):
        return {domain: data or {}}
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise FixError("The file has to consist of names with settings below them.")
    return data


def _units(data: dict[str, Any]) -> Counter[tuple[str, str]]:
    """Split a file into its smallest separate parts, such as one automation."""

    def text(value: Any) -> str:
        return yaml.safe_dump(value, allow_unicode=True, width=10**6)

    units: Counter[tuple[str, str]] = Counter()
    for key, value in data.items():
        domain = str(key).split(" ")[0]
        if isinstance(value, list):
            units.update((domain, text(item)) for item in value)
        elif isinstance(value, dict):
            units.update((domain, text({k: v})) for k, v in value.items())
        else:
            units[(domain, text(value))] += 1
    return units


def _changed_domains(path: Path, before: str, after: str) -> list[str]:
    """Check what changes, and return the parts of Home Assistant it's about."""
    old, new = _units(_parse(path, before)), _units(_parse(path, after))
    changed = (old - new) + (new - old)
    for domain, text in changed:
        if domain in BLOCKED:
            raise FixError(
                f"The section '{domain}' is off limits, because it's about access or "
                "code that runs by itself. It has to be edited by hand."
            )
        if PROTECTED.search(text):
            raise FixError("This part involves locks or alarms, which are off limits.")
        if FORBIDDEN.search(text) or BLOCKED_PLATFORM.search(text):
            raise FixError("This part uses a system-level action, which is off limits.")
    for _domain, text in new - old:
        if "!include" in text or "!env_var" in text:
            raise FixError("Including other files has to be done by hand.")
    return sorted({domain for domain, _text in changed})


async def _problems(hass: HomeAssistant) -> set[str]:
    result = await async_check_ha_config_file(hass)
    return {str(p.message) for p in [*result.errors, *result.warnings]}


# Changing files


def _back_up(root: Path, path: Path, text: str) -> None:
    folder = root / BACKUPS
    folder.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    name = str(path.relative_to(root)).replace("/", "__")
    write_utf8_file_atomic(str(folder / f"{stamp}__{name}"), text, private=True)
    for old in sorted(folder.glob("*.yaml"))[:-KEEP_BACKUPS]:
        old.unlink()


def _put(path: Path, text: str | None) -> None:
    if text is None:
        path.unlink(missing_ok=True)
        if path.parent.name and not any(path.parent.iterdir()):
            path.parent.rmdir()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    write_utf8_file_atomic(str(path), text)


async def _apply(
    hass: HomeAssistant, path: Path, before: str | None, after: str
) -> tuple[str, dict[str, Any]]:
    root = _root(hass)
    domains = _changed_domains(path, before or "", after)
    known = await _problems(hass)
    if before is not None:
        await hass.async_add_executor_job(_back_up, root, path, before)
    await hass.async_add_executor_job(_put, path, after)
    try:
        problems = await _problems(hass) - known
    except BaseException:
        await hass.async_add_executor_job(_put, path, before)
        raise
    if problems:
        await hass.async_add_executor_job(_put, path, before)
        raise FixError(
            "Home Assistant found a mistake, so the file was put back: "
            + " ".join(sorted(problems))[:800]
        )
    undo = {
        "kind": "yaml",
        "file": str(path.relative_to(root)),
        "before": before,
        "after": after,
    }
    return "Saved and checked. " + await _reload(hass, domains), undo


async def _reload(hass: HomeAssistant, domains: list[str]) -> str:
    """Load what can be loaded without a restart."""
    restart = []
    for domain in domains:
        if hass.services.has_service(domain, "reload"):
            await hass.services.async_call(domain, "reload", blocking=True)
        else:
            restart.append(domain)
    if restart:
        return f"Home Assistant needs a restart to use it ({', '.join(restart)})."
    return "It's active now."


async def async_edit(
    hass: HomeAssistant, name: str, old: str, new: str
) -> tuple[str, dict[str, Any]]:
    """Replace one piece of text in a file."""
    if name.strip() == AUTOMATIONS:
        raise FixError("Use update_automation or create_automation for this file.")
    if HIDDEN in old or HIDDEN in new:
        raise FixError(
            "Leave lines with hidden passwords out. Choose a smaller piece of text."
        )
    path = await hass.async_add_executor_job(_open, _root(hass), name)
    before = await hass.async_add_executor_job(_read, path)
    # Files that were edited on Windows keep their line endings.
    if "\r\n" in before:
        old, new = (t.replace("\r\n", "\n").replace("\n", "\r\n") for t in (old, new))
    count = before.count(old) if old else 0
    if count != 1:
        raise FixError(
            "That text isn't in the file. Read it again and copy it exactly."
            if count == 0
            else f"That text is in the file {count} times. Include more lines around it."
        )
    return await _apply(hass, path, before, before.replace(old, new))


def _new_path(root: Path, name: str) -> Path:
    packages = _packages(root)
    if packages is None:
        raise FixError("There is no packages folder in configuration.yaml.")
    path = root / name.removeprefix("/config/").strip()
    parts = (
        path.relative_to(packages).parts if path.is_relative_to(packages) else ()
    )
    folders = packages.is_dir() and any(p.is_dir() for p in packages.iterdir())
    base = packages.relative_to(root)
    if len(parts) != 2 and (folders or len(parts) != 1):
        raise FixError(f"New files go in {base}/<topic>/<name>.yaml.")
    if path.suffix != ".yaml" or not all(
        SLUG.fullmatch(p) for p in (*parts[:-1], path.stem)
    ):
        raise FixError("Use only lowercase letters, digits and underscores in names.")
    if path.exists():
        raise FixError("That file exists already. Use edit_yaml.")
    for other in packages.rglob("*.yaml") if packages.is_dir() else ():
        if other.stem == path.stem:  # Home Assistant would load only one of them
            raise FixError(
                f"The name {path.name} is used already in {other.relative_to(root)}. "
                "Home Assistant needs a different name for every package."
            )
    if path.parent.exists() and path.parent.resolve() != path.parent:
        raise FixError("That folder is a link to another place.")
    return path


async def async_create(
    hass: HomeAssistant, name: str, content: str
) -> tuple[str, dict[str, Any]]:
    """Add a file to the packages."""
    path = await hass.async_add_executor_job(_new_path, _root(hass), name)
    if not _parse(path, content):
        raise FixError("The file would be empty.")
    return await _apply(hass, path, None, content.rstrip() + "\n")


async def async_undo(hass: HomeAssistant, saved: dict[str, Any]) -> str:
    """Put a file back, unless it has changed since."""
    path = await hass.async_add_executor_job(_open, _root(hass), saved["file"])
    if await hass.async_add_executor_job(_read, path) != saved["after"]:
        raise FixError("That file has changed since, so it was left alone.")
    domains = _changed_domains(path, saved["after"], saved["before"] or "")
    await hass.async_add_executor_job(_put, path, saved["before"])
    return f"{saved['file']} is back to how it was. " + await _reload(hass, domains)
