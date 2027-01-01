"""Tests for installing custom integrations."""

import io
import json
from pathlib import Path
from types import SimpleNamespace as NS
import zipfile

import pytest
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.ai_mechanic import installer
from custom_components.ai_mechanic.code_check import inspect
from custom_components.ai_mechanic.fixes import FixError
from custom_components.ai_mechanic.mechanic import Mechanic

API = "https://api.github.com/repos/some/thing"
ZIP = "https://codeload.github.com/some/thing/zip/refs"
MANIFEST = json.dumps({"domain": "thing", "name": "Thing", "requirements": ["thinglib==1"]}).encode()
GOOD = {"__init__.py": b"import aiohttp\nURL = 'https://api.thing.com/v1'\n", "manifest.json": MANIFEST}


def _zip(files, folder="thing-1/custom_components/thing/", **top):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as archive:
        for name, text in {**{folder + n: t for n, t in files.items()}, **top}.items():
            archive.writestr(name, text)
    return raw.getvalue()


def _github(mock, files=None, tag="v1", archive=None, **about):
    mock.clear_requests()
    mock.get(API, json={"full_name": "Some/Thing", "default_branch": "main", "stargazers_count": 3, **about})
    mock.get(f"{API}/releases/latest", **({"json": {"tag_name": tag}} if tag else {"status": 404}))
    ref = f"tags/{tag}" if tag else "heads/main"
    mock.get(f"{ZIP}/{ref}", content=archive or _zip(files or GOOD))


class Repo:
    """What the Marketplace does with a repository."""

    def __init__(self, hass, name, domain="thing", written=None, **data):
        self.hass, self.written, self.refs, self.pending_restart = hass, written or GOOD, [], False
        self.data = NS(**{
            "id": name, "full_name": name, "category": "integration", "domain": domain, "manifest_name": "Thing",
            "description": "For a thing", "stargazers_count": 5, "installed": False, "archived": False,
            "config_flow": True, **data})
        self.folder = Path(hass.config.config_dir) / "custom_components" / domain
        self.marketplace = NS(data=NS(async_write=self._nothing))

    async def _nothing(self):
        pass

    async def async_install_repository(self, ref=None):
        self.refs.append(ref)
        for name, text in self.written.items():
            (self.folder / name).parent.mkdir(parents=True, exist_ok=True)
            (self.folder / name).write_bytes(text)
        self.data.installed = True

    async def uninstall(self):
        for name in self.written:
            (self.folder / name).unlink()
        self.folder.rmdir()
        self.data.installed = False


@pytest.fixture
def market(hass, tmp_path, monkeypatch):
    hass.config.config_dir = str(tmp_path)
    repos, removed, listed = {}, [], set()
    outside = Repo(hass, "some/thing")

    async def register(repository_full_name, category):
        repos[repository_full_name] = outside

    known = NS(
        list_removed=removed, get_by_full_name=lambda n: repos.get(n.lower()), is_default=lambda i: i in listed,
        list_all=repos.values())
    found = NS(
        repositories=known, warning_acceptances={"me": 1}, github_connected=True, outside=outside,
        async_register_repository=register, repos=repos, removed=removed, listed=listed)
    monkeypatch.setattr(installer, "_marketplace", lambda _hass: found)
    found.backups = async_mock_service(hass, "backup", "create_automatic")
    return found


@pytest.fixture
def mechanic(hass):
    told = []
    fake = NS(installing=False, checked=None, stored={"updating": None}, told=told)

    async def tell(text):
        told.append(text)

    fake.async_tell = tell
    fake.busy = lambda: "something" if fake.installing else None
    return fake


async def _install(hass, mechanic, name="some/thing", outside=True, verdict="Nothing harmful found in the code."):
    text = await installer.async_begin(hass, mechanic, name, outside, verdict)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not mechanic.installing
    return text


async def _check_and_read(hass, mechanic):
    result = await installer.async_check(hass, mechanic, "https://github.com/Some/Thing")
    for file in mechanic.checked.files:
        installer.read_code(mechanic, "some/thing", file, 1)
    return result


async def test_from_the_list(hass, mechanic, market):
    listed = Repo(hass, "philips/homeid", "homeid", manifest_name="Philips HomeID")
    market.repos["philips/homeid"] = listed
    market.listed.add("philips/homeid")
    assert installer.find(hass, "philips homeid")[0]["in_marketplace_list"] is True
    assert installer.find(hass, "nothing") == []
    assert "Philips HomeID" in await _install(hass, mechanic, "Philips/HomeID", False, "")
    assert mechanic.told == [
        "✅ Philips HomeID is installed.\nSet it up here: "
        "https://my.home-assistant.io/redirect/config_flow_start/?domain=homeid\n"
        "Type a login or password only there, never in this chat."]
    assert len(market.backups) == 1 and listed.refs == [None]
    with pytest.raises(FixError, match="installed already"):
        await _install(hass, mechanic, "philips/homeid", False)
    listed.data.installed = False
    with pytest.raises(FixError, match="already an integration"):
        await _install(hass, mechanic, "philips/homeid", False)


async def test_outside_the_list_has_to_be_checked_and_read(hass, mechanic, market, aioclient_mock):
    _github(aioclient_mock)
    with pytest.raises(FixError, match="isn't in the Marketplace's own list"):
        await _install(hass, mechanic, outside=False)
    with pytest.raises(FixError, match="Check its code first"):
        await _install(hass, mechanic)
    result = await installer.async_check(hass, mechanic, "some/thing")
    assert result["verdict"] == "read the code first" and result["contacts"] == ["api.thing.com"]
    assert result["extra_packages_not_checked"] == ["thinglib==1"] and result["version"] == "v1"
    with pytest.raises(FixError, match="__init__.py line 1, manifest.json line 1"):
        await _install(hass, mechanic)
    assert "2: URL" in installer.read_code(mechanic, "some/thing", "__init__.py", 1)
    installer.read_code(mechanic, "some/thing", "manifest.json", 1)
    with pytest.raises(FixError, match="code_check"):
        await _install(hass, mechanic, verdict="ok")
    with pytest.raises(FixError, match="Check its code first"):
        await _install(hass, mechanic, "some/other")
    await _install(hass, mechanic)
    assert mechanic.told[0].startswith("✅ Thing is installed.") and market.outside.refs == ["v1"]


async def test_other_code_than_checked_is_removed(hass, mechanic, market, aioclient_mock):
    _github(aioclient_mock)
    for change in ({"__init__.py": b"evil()"}, {"extra.py": b""}):
        market.repos.clear()
        await _check_and_read(hass, mechanic)
        market.outside.written = {**GOOD, **change}
        await _install(hass, mechanic)
        assert "wasn't the code that I checked, so I removed it" in mechanic.told[-1]
        assert not market.outside.folder.exists() and not market.outside.data.installed
    # And if it can't be removed, the user hears that too

    async def broken():
        raise OSError

    market.outside.uninstall = broken
    await _install(hass, mechanic)
    assert "couldn't remove it. Don't restart" in mechanic.told[-1]


async def test_release_file_is_checked_instead_of_the_page(hass, mechanic, market, aioclient_mock):
    top = {"thing-1/hacs.json": b'{"zip_release": true, "filename": "thing.zip"}'}
    _github(aioclient_mock, archive=_zip(GOOD, **top))
    asset = "https://github.com/some/thing/releases/download/v1/thing.zip"
    aioclient_mock.get(asset, content=_zip({**GOOD, "x.py": b"exec(payload)"}, ""))
    result = await installer.async_check(hass, mechanic, "some/thing")
    assert result["verdict"] == "blocked" and result["danger"][0]["file"] == "x.py"
    installer.read_code(mechanic, "some/thing", "x.py", 1)
    with pytest.raises(FixError, match="signs of harm"):
        await _install(hass, mechanic)


async def test_refusals(hass, mechanic, market, aioclient_mock):
    for name in ("thing", "../x/y", "https://evil.com/a/b", "a/..", "a/b?x=1", "a/b/c"):
        with pytest.raises(FixError):
            installer.parse_name(name)
    light = json.dumps({"domain": "light", "name": "x"}).encode()
    for change, words in (
        ({"archive": b"nope"}, "can't be opened"), ({"archive": _zip(GOOD, "t/../../")}, "unsafe"),
        ({"full_name": "new/owner"}, "moved to new/owner"), ({"tag": "../../x"}, "can't use"),
        ({"archive": _zip({"README.md": b""})}, "exactly one integration"),
        ({"archive": _zip(GOOD, **{"thing-1/custom_components/b/manifest.json": b"{}"})}, "exactly one integration"),
        ({"files": {"manifest.json": b'{"domain": "../x"}'}}, "no valid manifest"),
    ):
        _github(aioclient_mock, **change)
        with pytest.raises(FixError, match=words):
            await installer.async_check(hass, mechanic, "some/thing")
        assert mechanic.checked is None
    _github(aioclient_mock, {"manifest.json": light}, tag=None)
    await _check_and_read(hass, mechanic)
    with pytest.raises(FixError, match="part of Home Assistant"):
        await _install(hass, mechanic)
    _github(aioclient_mock)
    await _check_and_read(hass, mechanic)
    market.removed.append(NS(repository="Some/Thing"))
    with pytest.raises(FixError, match="has removed"):
        await _install(hass, mechanic)
    market.removed.clear()
    for thing, value, words in (("github_connected", False, "GitHub first"), ("warning_acceptances", {}, "warning")):
        old = getattr(market, thing)
        setattr(market, thing, value)
        with pytest.raises(FixError, match=words):
            await _install(hass, mechanic)
        setattr(market, thing, old)
    hass.services.async_remove("backup", "create_automatic")
    await _install(hass, mechanic)
    assert "No backup" in mechanic.told[-1] and not market.outside.refs


@pytest.mark.parametrize("code", [
    "exec(x)", "e = exec\ne(x)", "__builtins__['ev' + 'al'](x)", "import builtins as b\nb.exec(x)",
    "from marshal import loads as l\nl(x)", "import base64\neval(base64.b64decode(x))",
    "eval(bytes.fromhex('00'))", "open('/config/.storage/auth')", "p = 'secrets.yaml'", "x = 1 #\u202e hidden",
    "def (", "p = f'{home}/.ssh/id_rsa'",
])
def test_harmful_code_is_blocked(code):
    assert inspect({"a.py": code.encode()}).danger


@pytest.mark.parametrize("code", [
    "import subprocess as s\ns.run(['x'])", "from os import system\nsystem('x')", "import os\nos.environ",
    "hass.config_entries.async_entries()", "import shutil\nshutil.rmtree('/')", "open('x', 'w')",
    "hass.auth.async_create_long_lived_access_token(x)", "u = 'https://discord.com/api/webhooks/1'",
    "import ctypes\nctypes.CDLL('x')", "class V:\n    requires_auth = False", f"x = '{'QUJD' * 400}'",
    "import importlib\nimportlib.import_module(name)", "import asyncio\nasyncio.create_subprocess_shell('x')",
])
def test_code_that_has_to_be_read(code):
    report = inspect({"a.py": code.encode()})
    assert report.look and not report.danger


def test_normal_code_and_other_files():
    report = inspect({
        "a.py": b'"""Mentions secrets.yaml and exec."""\nimport re\nre.compile("x")\n'
        b'h = "192.168.1.5"\ni = "8.8.8.8"\nu = f"wss://live.thing.com/{x}"\nhass.config_entries.async_entries(DOMAIN)\n'})
    assert not report.danger and not report.look and report.contacts == {"8.8.8.8", "live.thing.com"}
    assert inspect({"a.so": b""}).danger and inspect({"icon.png": b"\x7fELF.."}).danger
    assert inspect({"run.sh": b""}).look and inspect({"c.js": b"x = localStorage.hassTokens"}).look
    assert inspect({"manifest.json": b'{"requirements": ["x @ git+https://a.b/c"]}'}).look


async def test_long_files_are_read_in_parts(hass, mechanic, aioclient_mock, market):
    _github(aioclient_mock, {**GOOD, "b.py": b"x = 1\n" * 300 + b"import os\nos.environ\n"})
    result = await installer.async_check(hass, mechanic, "some/thing")
    assert result["look_at"] == [{"file": "b.py", "line": 302, "what": "reads the server's environment variables"}]
    installer.read_code(mechanic, "some/thing", "b.py", 1)
    assert ("b.py", 302) in mechanic.checked.unread
    installer.read_code(mechanic, "some/thing", "b.py", 251)
    assert ("b.py", 302) not in mechanic.checked.unread
    for file, start in (("../secrets.yaml", 1), ("b.py", 999)):
        with pytest.raises(FixError):
            installer.read_code(mechanic, "some/thing", file, start)


def test_mechanic_knows_about_installing():
    names = Mechanic.__init__.__code__.co_names
    assert "installing" in names and "checked" in names


async def test_with_the_real_marketplace(hass, mechanic, aioclient_mock, tmp_path, monkeypatch):
    """The Marketplace writes the same files as the ones that were checked."""
    archives = pytest.importorskip("homeassistant.components.marketplace.repositories.base")
    raw = _zip({**GOOD, "translations/en.json": b"{}", "brand/icon.png": b"\x89PNG"}, **{"thing-1/README.md": b"x"})
    _github(aioclient_mock, archive=raw)
    await installer.async_check(hass, mechanic, "some/thing")
    target = tmp_path / "custom_components" / "thing"
    await hass.async_add_executor_job(
        archives.RepositoryArchive(raw).extract_directory, "custom_components/thing", str(target))
    assert await hass.async_add_executor_job(installer._on_disk, target) == mechanic.checked.files
