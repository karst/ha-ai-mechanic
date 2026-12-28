"""Look for harmful things in the code of an integration, without running it.

This can't prove that code is safe. It finds what is almost never honest
("danger", which can't be installed) and places that deserve a look, which
Claude has to read before it can ask the user for approval.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
import json
import re
from typing import Any

HIDDEN_CHARS = re.compile("[\u200b\u200e\u200f\u202a-\u202e\u2060\u2066-\u2069]")
UNREADABLE = re.compile(r"[A-Za-z0-9+/=_\\\s-]{1000,}")
HOST = re.compile(r"(?:https?|wss?|mqtts?|tcp|ftp)://([\w.-]+\.\w+)", re.I)
PUBLIC_IP = re.compile(
    r"^(?!10\.|127\.|0\.|255\.|192\.168\.|169\.254\.|172\.(?:1[6-9]|2\d|3[01])\.|2[2-5]\d\.)"
    r"(?:\d{1,3}\.){3}\d{1,3}$"
)
PROGRAMS = (".so", ".pyd", ".dll", ".exe", ".dylib", ".pyc", ".pyo", ".pth")
PACKED = (".sh", ".bat", ".ps1", ".whl", ".zip", ".tar", ".gz", ".xz", ".7z", ".jar", ".dex", ".apk", ".bin")
MAGIC = (b"\x7fELF", b"MZ\x90", b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe")

STOLEN = re.compile(
    r"\.storage/auth|auth_provider\.homeassistant|secrets\.yaml|\.ssh/|id_rsa|id_ed25519|/etc/shadow", re.I
)
PRIVATE = re.compile(
    r"\.storage|home-assistant_v2|core\.config_entries|docker\.sock|/etc/passwd|/proc/|\.aws|\.env$", re.I
)
DROPS = re.compile(
    r"pastebin\.com|discord(?:app)?\.com/api/webhooks|api\.telegram\.org|ngrok|webhook\.site|transfer\.sh|"
    r"requestbin|pipedream\.net|trycloudflare\.com|\.onion", re.I
)
DECODES = re.compile(
    r"^(?:base64\.\w+|binascii\.\w+|zlib\.\w+|gzip\.\w+|bz2\.\w+|lzma\.\w+|codecs\.decode|bytes\.fromhex|"
    r"bytearray\.fromhex|marshal\.loads|urllib\.request\.urlopen|requests\.\w+)$"
)
CALLS = (
    (r"subprocess\.\w+|os\.(?:system|popen|exec\w+|spawn\w+|posix_spawn\w*)|pty\.\w+|"
     r"asyncio\.create_subprocess_\w+", "starts another program"),
    (r"eval|compile|__import__|pickle\.loads?|dill\.loads?|ctypes\.\w+(?:\.\w+)*|types\.(?:CodeType|FunctionType)|"
     r"runpy\.\w+|importlib\.(?:import_module|util\.\w+)", "runs or loads code while it's running"),
    (r"os\.(?:getenv|environ\.get)", "reads the server's environment variables"),
    (r"shutil\.rmtree|os\.(?:remove|unlink|rmdir|removedirs)", "deletes files"),
    (r"(?:homeassistant\.)?(?:util\.package\.)?install_package|"
     r"homeassistant\.(?:util\.package\.install_package|requirements\.\w+)", "installs extra packages"),
)
METHODS = {
    "async_create_long_lived_access_token": "works with Home Assistant logins",
    "async_create_refresh_token": "works with Home Assistant logins",
    "async_create_access_token": "works with Home Assistant logins",
    "async_create_user": "works with Home Assistant logins",
    "async_create_system_user": "works with Home Assistant logins",
    "async_get_users": "works with Home Assistant logins",
    "write_text": "writes files",
    "write_bytes": "writes files",
    "unlink": "deletes files",
    "import_module": "runs or loads code while it's running",
}
BROWSER = re.compile(r"hassTokens|document\.cookie|\beval\s*\(|new Function\s*\(|\batob\s*\(")


@dataclass
class Report:
    """What was found."""

    danger: list[dict[str, Any]] = field(default_factory=list)
    look: list[dict[str, Any]] = field(default_factory=list)
    contacts: set[str] = field(default_factory=set)
    packages: list[str] = field(default_factory=list)
    lines: dict[str, int] = field(default_factory=dict)

    def add(self, kind: str, file: str, line: int, what: str) -> None:
        """Add a finding, once per line."""
        found = {"file": file, "line": line, "what": what}
        group = getattr(self, kind)
        if found not in group:
            group.append(found)


class _Reader(ast.NodeVisitor):
    def __init__(self, report: Report, file: str) -> None:
        self.report = report
        self.file = file
        self.names: dict[str, str] = {}
        self.docs: set[int] = set()

    def add(self, kind: str, node: ast.AST, what: str) -> None:
        self.report.add(kind, self.file, getattr(node, "lineno", 1), what)

    def prepare(self, tree: ast.AST) -> None:
        """Learn the names of imports, and skip loose texts such as docstrings."""
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.names[alias.asname or alias.name.split(".")[0]] = (
                        alias.name if alias.asname else alias.name.split(".")[0]
                    )
            elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
                for alias in node.names:
                    self.names[alias.asname or alias.name] = f"{node.module}.{alias.name}"
            elif isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
                self.docs.add(id(node.value))

    def resolve(self, node: ast.AST) -> str:
        if isinstance(node, ast.Name):
            return self.names.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            return f"{self.resolve(node.value)}.{node.attr}"
        if isinstance(node, ast.Call):
            return f"{self.resolve(node.func)}()"
        return "?"

    def visit_Name(self, node: ast.Name) -> None:  # noqa: N802
        if node.id in ("exec", "__builtins__") or self.names.get(node.id) in (
            "builtins", "builtins.exec", "builtins.eval", "marshal", "marshal.loads"
        ):
            self.add("danger", node, "runs hidden or built-up code")

    def visit_Attribute(self, node: ast.Attribute) -> None:  # noqa: N802
        if self.resolve(node) == "os.environ":
            self.add("look", node, "reads the server's environment variables")
        self.generic_visit(node)

    def visit_ClassDef(self, node: ast.ClassDef) -> None:  # noqa: N802
        for part in node.body:
            targets = getattr(part, "targets", None) or [getattr(part, "target", None)]
            value = getattr(part, "value", None)
            if (
                any(isinstance(t, ast.Name) and t.id == "requires_auth" for t in targets)
                and isinstance(value, ast.Constant)
                and value.value is False
            ):
                self.add("look", part, "opens an address in Home Assistant without a login")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:  # noqa: N802
        name = self.resolve(node.func)
        for pattern, what in CALLS:
            if re.fullmatch(pattern, name):
                self.add("look", node, what)
        if name in ("eval", "compile") and any(
            isinstance(n, ast.Call) and DECODES.match(self.resolve(n.func))
            for arg in node.args
            for n in ast.walk(arg)
        ):
            self.add("danger", node, "runs hidden or built-up code")
        if isinstance(node.func, ast.Attribute):
            if what := METHODS.get(node.func.attr):
                self.add("look", node, what)
            if node.func.attr == "async_entries" and not node.args and not node.keywords:
                self.add("look", node, "reads the settings of other integrations")
        mode = node.args[1] if name == "open" and len(node.args) > 1 else next(
            (k.value for k in node.keywords if k.arg == "mode"), None
        )
        if name in ("open", "io.open") and isinstance(mode, ast.Constant) and set(str(mode.value)) & set("wax+"):
            self.add("look", node, "writes files")
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:  # noqa: N802
        if id(node) in self.docs:
            return
        value = node.value
        if isinstance(value, bytes):
            value = value.decode("latin-1")
        if not isinstance(value, str):
            return
        if STOLEN.search(value):
            self.add("danger", node, "names a file with passwords or logins")
        elif PRIVATE.search(value):
            self.add("look", node, "names private files of Home Assistant or the server")
        if DROPS.search(value):
            self.add("look", node, "names a service that is often used to pass on stolen data")
        if UNREADABLE.search(value):
            self.add("look", node, "holds a long unreadable text")
        self.report.contacts.update(h.lower() for h in HOST.findall(value))
        if PUBLIC_IP.match(value):
            self.report.contacts.add(value)


def _python(report: Report, file: str, raw: bytes) -> None:
    try:
        text = raw.decode("utf-8")
        tree = ast.parse(text)
        reader = _Reader(report, file)
        reader.prepare(tree)
        reader.visit(tree)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        report.add("danger", file, 1, "can't be read as normal Python code")
        return
    for number, line in enumerate(text.splitlines(), 1):
        if HIDDEN_CHARS.search(line):
            report.add("danger", file, number, "has invisible characters that can hide code")
        if len(line) > 2000:
            report.add("look", file, number, "has an unusually long line")


def _manifest(report: Report, file: str, raw: bytes) -> None:
    try:
        wanted = json.loads(raw).get("requirements") or []
        report.packages = [str(r)[:120] for r in wanted]
    except (ValueError, AttributeError, TypeError):
        report.add("danger", file, 1, "has a manifest that can't be read")
        return
    if any("://" in r or "@" in r for r in report.packages):
        report.add("look", file, 1, "installs a package from outside the normal package index")


def inspect(files: dict[str, bytes]) -> Report:
    """Return what stands out in these files."""
    report = Report()
    for file, raw in sorted(files.items()):
        name = file.lower()
        report.lines[file] = raw.count(b"\n") + 1
        if name.endswith(PROGRAMS) or raw.startswith(MAGIC):
            report.add("danger", file, 1, "is a compiled program that nobody can read")
        elif name.endswith((".py", ".pyw")):
            _python(report, file, raw)
        elif file == "manifest.json":
            _manifest(report, file, raw)
        elif name.endswith(PACKED) or raw.startswith(b"#!"):
            report.add("look", file, 1, "is a script or packed file")
        elif name.endswith((".js", ".mjs", ".ts", ".html", ".svg")):
            for number, line in enumerate(raw.decode("utf-8", "replace").splitlines(), 1):
                if BROWSER.search(line):
                    report.add("look", file, number, "has browser code that can reach logins or run hidden code")
    return report
