"""Code-quality ratchet: logger in every module, docstrings everywhere, constants documented, no print()."""

import ast
import json
import logging
from pathlib import Path

import pytest

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[3]
"""The `app/` folder under test."""

LAYERS = ("backend", "server", "mcp_servers", "desktop", "tests")
"""Python packages covered by the policies (desktop = the window and the packaged exe's entry point)."""


def python_files() -> list[Path]:
    """Return every Python module of the covered layers."""
    files: list[Path] = []
    for layer in LAYERS:
        files.extend(path for path in (APP_DIR / layer).rglob("*.py") if "results" not in path.parts)
    return sorted(files)


def parse(path: Path) -> ast.Module:
    """Parse a module."""
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


@pytest.mark.parametrize("path", python_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_module_defines_logger(path):
    """Every non-empty module (except package markers) defines a module-level `logger`."""
    tree = parse(path)
    if path.name == "__init__.py":
        return
    names = {target.id for node in tree.body if isinstance(node, ast.Assign) for target in node.targets if isinstance(target, ast.Name)}
    assert "logger" in names, f"{path.name} has no module-level logger"


@pytest.mark.parametrize("path", python_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_no_print_calls(path):
    """print() is forbidden (stdout is the MCP protocol channel for servers)."""
    calls = [node for node in ast.walk(parse(path)) if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "print"]
    assert not calls, f"print() in {path.name} line {calls[0].lineno}"


@pytest.mark.parametrize("path", python_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_functions_and_classes_have_docstrings(path):
    """Every function, method and class has a docstring (dunders except __init__ exempt)."""
    missing = []
    for node in ast.walk(parse(path)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name.startswith("__") and node.name != "__init__":
                continue
            if not ast.get_docstring(node):
                missing.append(f"{node.name}:{node.lineno}")
    assert not missing, f"{path.name} missing docstrings: {missing}"


@pytest.mark.parametrize("path", python_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_subprocesses_never_open_a_console_window(path):
    """Every subprocess.run/Popen passes creationflags (CREATE_NO_WINDOW): no CMD window may pop up for the user."""
    missing = []
    for node in ast.walk(parse(path)):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("run", "Popen", "call", "check_output"):
            owner = node.func.value
            if isinstance(owner, ast.Name) and owner.id == "subprocess" and not any(k.arg == "creationflags" for k in node.keywords):
                missing.append(node.lineno)
    assert not missing, f"{path.name} subprocess without creationflags at lines {missing}"


@pytest.mark.parametrize("path", python_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_module_constants_are_documented(path):
    """Module-level UPPER_CASE constants (plain or annotated) are followed by an attribute docstring."""
    tree = parse(path)
    missing = []
    for index, node in enumerate(tree.body):
        target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else node.target if isinstance(node, ast.AnnAssign) else None
        if isinstance(target, ast.Name):
            name = target.id
            if name.isupper() and not name.startswith("_"):
                following = tree.body[index + 1] if index + 1 < len(tree.body) else None
                documented = isinstance(following, ast.Expr) and isinstance(getattr(following, "value", None), ast.Constant) and isinstance(following.value.value, str)
                if not documented:
                    missing.append(name)
    assert not missing, f"{path.name} undocumented constants: {missing}"


PRODUCTION_LAYERS = ("backend", "server", "mcp_servers", "desktop")
"""Layers whose I/O must be guarded (tests are checked by the other policies)."""

IO_QUALIFIED_CALLS = {
    "open", "os.replace", "os.remove", "os.unlink", "os.rename", "os.makedirs", "os.mkdir", "os.rmdir", "os.listdir",
    "os.scandir", "os.startfile", "json.load", "json.loads", "shutil.copy", "shutil.copy2", "shutil.copyfile",
    "shutil.copytree", "shutil.move", "shutil.rmtree", "subprocess.run", "subprocess.Popen", "subprocess.call",
    "subprocess.check_call", "subprocess.check_output", "requests.get", "requests.post", "requests.request",
    "httpx.get", "httpx.post", "urllib.request.urlopen", "urlopen", "sqlite3.connect", "webbrowser.open",
}
"""Calls that touch disk, processes, network or databases (same list as Ignite Chat §3.7)."""

IO_METHOD_SUFFIXES = (".read_text", ".write_text", ".read_bytes", ".write_bytes", "messages.create", ".urlopen")
"""Method-call suffixes for pathlib I/O and provider SDK requests."""


def dotted(node: ast.AST) -> str:
    """Dotted name of a call target ('' when dynamic)."""
    parts: list[str] = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    elif isinstance(node, ast.Call):
        parts.append(dotted(node.func) + "()")
    else:
        return ""
    return ".".join(reversed(parts))


def is_io_call(call: ast.Call) -> bool:
    """True when a call crosses an I/O boundary."""
    name = dotted(call.func)
    return bool(name) and (name in IO_QUALIFIED_CALLS or "windll" in name.split(".") or name.endswith(IO_METHOD_SUFFIXES))


def unguarded_io_calls(func: ast.AST) -> list[ast.Call]:
    """I/O calls in `func`'s own body (not nested defs) outside any `try` body."""
    found: list[ast.Call] = []

    def visit(node: ast.AST, guarded: bool) -> None:
        """Walk `node`, tracking whether it sits inside a `try` body of the same function."""
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)) and node is not func:
            return
        if isinstance(node, ast.Try):
            for child in node.body:
                visit(child, True)
            for child in [*node.handlers, *node.orelse, *node.finalbody]:
                visit(child, guarded)
            return
        if isinstance(node, ast.Call) and not guarded and is_io_call(node):
            found.append(node)
        for child in ast.iter_child_nodes(node):
            visit(child, guarded)

    for statement in func.body:
        visit(statement, False)
    return found


def handler_logs_or_raises(handler: ast.ExceptHandler) -> bool:
    """True when an `except` body logs or re-raises (an optional-import guard `except ImportError` is allowed)."""
    if isinstance(handler.type, ast.Name) and handler.type.id in ("ImportError", "ModuleNotFoundError"):
        return True
    for node in ast.walk(handler):
        if isinstance(node, ast.Raise):
            return True
        if isinstance(node, ast.Call) and "logger" in dotted(node.func).split(".")[0].lower():
            return True
    return False


def production_files() -> list[Path]:
    """Python modules of the production layers."""
    return [path for path in python_files() if path.relative_to(APP_DIR).parts[0] in PRODUCTION_LAYERS]


@pytest.mark.parametrize("path", python_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_imports_only_at_module_top(path):
    """No import inside functions or classes; optional/OS-specific deps use a top-level try/except ImportError."""
    nested = []
    for node in ast.walk(parse(path)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            nested.extend(f"{node.name}:{inner.lineno}" for inner in ast.walk(node) if isinstance(inner, (ast.Import, ast.ImportFrom)))
    assert not nested, f"{path.name} imports inside functions/classes: {nested}"


ENV_READERS = ("os.getenv", "os.environ.get", "get_secret")
"""Calls whose first argument names an environment variable."""

ENV_TABLE_FUNCTIONS = {("backend/core/settings.py", "get_settings")}
"""The central env → Settings table, where each env name sits next to its Field (the only literal names allowed in a body)."""


def env_literals_in_functions(path: Path) -> list[str]:
    """Env var names written as string literals inside function bodies (they belong in documented constants below the imports)."""
    relative = path.relative_to(APP_DIR).as_posix()
    found = []
    for func in ast.walk(parse(path)):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)) or (relative, func.name) in ENV_TABLE_FUNCTIONS:
            continue
        for node in ast.walk(func):
            if isinstance(node, ast.Call) and dotted(node.func) in ENV_READERS and node.args and isinstance(node.args[0], ast.Constant):
                found.append(f"{func.name}:{node.lineno}:{node.args[0].value}")
            elif isinstance(node, ast.Subscript) and dotted(node.value) == "os.environ" and isinstance(node.slice, ast.Constant):
                found.append(f"{func.name}:{node.lineno}:{node.slice.value}")
    return found


@pytest.mark.parametrize("path", production_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_env_names_are_constants_below_the_imports(path):
    """Owner rule (2026-11-10): every env var a module reads is a documented constant right below its imports;
    the value is still read when used (config layers, Key Vault and tests set the environment after import)."""
    offenders = env_literals_in_functions(path)
    assert not offenders, f"{path.name}: move these env names to constants below the imports: {offenders}"


TUNABLE_SEGMENTS = {
    "SECONDS", "TIMEOUT", "CHARS", "BYTES", "LIMIT", "MAX", "MIN", "RECORDS", "BATCH", "ROWS", "RETRIES", "ATTEMPTS",
    "INTERVAL", "COOLDOWN", "SIZE", "ITEMS", "LOOKUPS", "PAGES", "DAYS", "HOURS", "MINUTES", "PERCENT", "THRESHOLD",
    "COUNT", "WINDOW", "LINES", "RESULTS", "SCORE", "PENALTY", "CONFIDENCE", "MARGIN", "TTL", "DELAY", "GRANTS",
    "MESSAGES", "PATHS", "REFRESH", "FILES", "TRACKS", "RUN",
}
"""Name parts that mark a module constant as a tuning knob (timeouts, limits, batches, retries, scoring)."""

CODE_INVARIANTS = {
    ("server/main.py", "MIN_TOKEN_CHARS"): "security floor of the engine token; configuration must not lower it",
    ("mcp_servers/business/reconciliation.py", "NO_CHARGE_TOTAL"): "rounding fact: a total below half a cent prints as 0.00",
    ("mcp_servers/media/spotify_server.py", "MAX_ITEMS_PER_ADD"): "Spotify Web API limit per request",
    ("mcp_servers/media/apple_music_server.py", "MAX_TRACKS_PER_ADD"): "Apple Music API limit per request",
}
"""Numeric constants that stay in code on purpose (protocol facts and security floors), with the reason."""

TUNING_JSON = APP_DIR / "config" / "tuning.json"
"""The versioned tuning table."""


def literal_number(node: ast.AST) -> bool:
    """True for a numeric literal or arithmetic of numeric literals (e.g. 25 * 1024 * 1024)."""
    if isinstance(node, ast.Constant):
        return isinstance(node.value, (int, float)) and not isinstance(node.value, bool)
    return isinstance(node, ast.BinOp) and literal_number(node.left) and literal_number(node.right)


def tunable_literals(path: Path) -> list[str]:
    """Module-level tuning knobs written as numeric literals instead of `tuning(section, key)`."""
    relative = path.relative_to(APP_DIR).as_posix()
    found = []
    for node in parse(path).body:
        target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else getattr(node, "target", None)
        value = getattr(node, "value", None)
        if not isinstance(target, ast.Name) or value is None or not target.id.isupper():
            continue
        if set(target.id.split("_")) & TUNABLE_SEGMENTS and literal_number(value) and (relative, target.id) not in CODE_INVARIANTS:
            found.append(f"{target.id}:{node.lineno}")
    return found


def tuning_references() -> set[tuple[str, str]]:
    """Every (section, key) read through `tuning("section", "key")` in the production layers."""
    found = set()
    for path in production_files():
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Call) and dotted(node.func) == "tuning" and len(node.args) == 2 \
                    and all(isinstance(arg, ast.Constant) and isinstance(arg.value, str) for arg in node.args):
                found.add((node.args[0].value, node.args[1].value))
    return found


@pytest.mark.parametrize("path", production_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_tuning_knobs_live_in_tuning_json(path):
    """Owner rule (2026-11-12): timeouts, limits, batches, retries and scoring weights come from app/config/tuning.json
    (`tuning(section, key)`); only the documented CODE_INVARIANTS stay as literals."""
    offenders = tunable_literals(path)
    assert not offenders, f"{path.name}: move to app/config/tuning.json and read with tuning(): {offenders}"


def test_tuning_json_and_the_code_agree():
    """Every tuning() reference exists in tuning.json with a number, and every key in tuning.json is used by some module."""
    table = json.loads(TUNING_JSON.read_text(encoding="utf-8"))
    keys = {(section, key) for section, values in table.items() for key in values}
    used = tuning_references()
    assert used - keys == set(), f"referenced but missing in tuning.json: {sorted(used - keys)}"
    assert keys - used == set(), f"in tuning.json but unused: {sorted(keys - used)}"
    bad = [f"{s}.{k}" for s, values in table.items() for k, v in values.items() if isinstance(v, bool) or not isinstance(v, (int, float))]
    assert not bad, f"tuning.json values must be numbers: {bad}"


def test_code_invariants_are_still_in_the_code():
    """Every documented invariant still exists (a stale exception would hide a new literal)."""
    for (relative, name), reason in CODE_INVARIANTS.items():
        assert any(isinstance(n, ast.Assign) and any(getattr(t, "id", "") == name for t in n.targets)
                   for n in parse(APP_DIR / relative).body), f"{relative}:{name} ({reason}) no longer exists"


@pytest.mark.parametrize("path", python_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_no_wildcard_imports(path):
    """`from module import *` is forbidden."""
    stars = [node.lineno for node in ast.walk(parse(path)) if isinstance(node, ast.ImportFrom) and any(a.name == "*" for a in node.names)]
    assert not stars, f"{path.name} wildcard imports at lines {stars}"


@pytest.mark.parametrize("path", production_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_io_boundaries_are_guarded(path):
    """I/O calls run inside `try` (or the function documents `Raises:`) and every `except` logs or re-raises."""
    tree = parse(path)
    unguarded = [
        f"{func.name}:{call.lineno}:{dotted(call.func)}"
        for func in ast.walk(tree) if isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)) and "Raises:" not in (ast.get_docstring(func) or "")
        for call in unguarded_io_calls(func)
    ]
    silent = [handler.lineno for handler in ast.walk(tree) if isinstance(handler, ast.ExceptHandler) and not handler_logs_or_raises(handler)]
    assert not unguarded, f"{path.name}: wrap in try/except or document Raises: {unguarded}"
    assert not silent, f"{path.name}: except handlers must log or re-raise (lines {silent})"


@pytest.mark.parametrize("path", production_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_pydantic_fields_have_descriptions(path):
    """Every Pydantic model field is declared with Field(..., description=...)."""
    missing = []
    for cls in (n for n in ast.walk(parse(path)) if isinstance(n, ast.ClassDef) and any(dotted(b).endswith("BaseModel") for b in n.bases)):
        for node in cls.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id != "model_config":
                value = node.value
                if not (isinstance(value, ast.Call) and dotted(value.func).endswith("Field") and any(k.arg == "description" for k in value.keywords)):
                    missing.append(f"{cls.name}.{node.target.id}")
    assert not missing, f"{path.name}: use Field(..., description=...) for {missing}"


def test_policy_checkers_detect_violations():
    """The checkers flag an unguarded open(), a silent handler and a nested import, and accept the good forms."""
    bad = ast.parse("def f(p):\n    import os\n    return open(p).read()\n\ndef g():\n    try:\n        x = 1\n    except ValueError:\n        pass\n")
    good = ast.parse("def f(p):\n    try:\n        return open(p).read()\n    except OSError:\n        logger.warning('x')\n        return ''\n")
    assert unguarded_io_calls(bad.body[0]) and not unguarded_io_calls(good.body[0])
    assert not handler_logs_or_raises(next(n for n in ast.walk(bad) if isinstance(n, ast.ExceptHandler)))
    assert handler_logs_or_raises(next(n for n in ast.walk(good) if isinstance(n, ast.ExceptHandler)))
    assert any(isinstance(n, ast.Import) for n in ast.walk(bad.body[0]))
    logger.info("Policy checker self-test passed")
