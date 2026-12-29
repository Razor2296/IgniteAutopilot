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


CODE_INVARIANTS = {
    ("server/main.py", "MIN_TOKEN_CHARS"): "security floor of the engine token; configuration must not lower it",
    ("server/main.py", "TOKEN_FILE_NAME"): "contract with the desktop launcher, which reads the same token file",
    ("server/main.py", "TOKEN_HEADER"): "HTTP contract shared by the window bridge, the desktops and the cloud gateway",
    ("server/main.py", "ENGINE_VERSION"): "version of this code, not a setting",
    ("backend/tools/mcp_gateway.py", "TOKEN_HEADER"): "same HTTP header contract, ASGI byte form",
    ("backend/core/runtime.py", "RUN_MODULE_FLAG"): "command-line contract between the launcher, the registry and the exe",
    ("backend/core/runtime.py", "ENGINE_FLAG"): "command-line contract with the installer's autostart entry",
    ("desktop/autopilot.py", "ALLOWED_MODULE_PREFIXES"): "security allowlist of modules the exe may run",
    ("backend/tools/mcp_host.py", "CHILD_ENV_ALLOWLIST"): "security list: secrets never leak to MCP servers through it",
    ("backend/tools/mcp_host.py", "QUALIFIED_SEPARATOR"): "tool-name format the models and the UI parse",
    ("backend/tools/mcp_host.py", "NO_OUTPUT"): "sentinel the watchers compare against",
    ("backend/tools/mcp_host.py", "PLAIN_SUMMARY_ARG"): "argument name contract between the host and the agent",
    ("mcp_servers/core/system_server.py", "PROTECTED_PROCESSES"): "security list of processes never killed",
    ("mcp_servers/shared/secure_store.py", "ENTROPY"): "DPAPI entropy; changing it makes every stored token unreadable",
    ("mcp_servers/business/conciliacion_pagos/payment_inbox.py", "DEFENDER_THREAT_EXIT"): "MpCmdRun exit-code protocol",
    ("mcp_servers/business/conciliacion_pagos/payment_inbox.py", "CLAMSCAN_THREAT_EXIT"): "clamscan exit-code protocol",
    ("mcp_servers/apps/steam_session.py", "PLATFORM_STEAM_CLIENT"): "Steam API enum",
    ("mcp_servers/apps/steam_session.py", "ERESULT_OK"): "Steam API enum",
    ("mcp_servers/apps/steam_server.py", "STEAM_ID64_BASE"): "SteamID64 arithmetic",
    ("mcp_servers/business/office_server.py", "WORD_PDF_FORMAT"): "Microsoft Office COM enum",
    ("mcp_servers/business/office_server.py", "EXCEL_PDF_FORMAT"): "Microsoft Office COM enum",
    ("mcp_servers/business/office_server.py", "POWERPOINT_PDF_FORMAT"): "Microsoft Office COM enum",
    ("mcp_servers/business/conciliacion_pagos/flow_store.py", "DOCUMENT_STATUSES"): "data contract: CHECK constraint of ignite_flow.documents",
    ("mcp_servers/business/conciliacion_pagos/flow_store.py", "REJECT_REASONS"): "data contract: CHECK constraints of ignite_flow",
    ("mcp_servers/business/conciliacion_pagos/flow_store.py", "PAYMENT_KINDS"): "data contract: kinds stored in ignite_flow and read by dbt",
    ("mcp_servers/business/conciliacion_pagos/flow_store.py", "FLOW_DBT_SQL_DIR"): "repository layout: dbt-owned runtime DDL directory",
    ("mcp_servers/business/conciliacion_pagos/flow_store.py", "TABLE_SCHEMA_SQL"): "runtime database bootstrap: schema/table DDL maintained under dbt",
    ("mcp_servers/business/conciliacion_pagos/flow_store.py", "CONSTRAINTS_SQL"): "runtime database bootstrap: relational constraints maintained separately under dbt",
    ("mcp_servers/business/conciliacion_pagos/flow_store.py", "SCHEMA_SQL"): "runtime database bootstrap order: tables first, then relational constraints",
    ("backend/tools/memory.py", "SEARCH_PATH"): "data contract: the Neon schemas of the memory",
    ("mcp_servers/media/spotify_server.py", "MAX_ITEMS_PER_ADD"): "Spotify Web API limit per request",
    ("mcp_servers/media/apple_music_server.py", "MAX_TRACKS_PER_ADD"): "Apple Music API limit per request",
    ("backend/core/runtime.py", "DATA_FOLDER_NAME"): "bootstrap: needed to find the per-machine configuration itself",
    ("backend/core/module_config.py", "MODULES_FILE"): "bootstrap: the name of the configuration file itself",
    ("backend/core/settings.py", "INSTALL_LANGUAGE_FILE"): "contract with the Inno Setup installer, which writes this marker",
    ("backend/core/settings.py", "INSTALL_LANGUAGES"): "contract with the installer's language choices",
    ("mcp_servers/business/conciliacion_pagos/tools.py", "LOCAL_SOURCE_PREFIXES"): "syntax of source locations parsed by the code",
    ("mcp_servers/business/database_server.py", "READ_PREFIXES"): "security: the read-only SQL validator",
    ("backend/core/setup_check.py", "PROVIDER_SECRETS"): "env var names (configuration keys themselves)",
    ("backend/processors/agent.py", "ACTION_STATUS_KEYS"): "code ↔ i18n key mapping",
    ("backend/processors/agent.py", "RUN_OUTCOME_KEYS"): "code ↔ i18n key mapping",
    ("backend/processors/brains.py", "PROVIDERS"): "providers that have a brain class in this code",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "REASON_AMOUNT"): "data contract: reason codes stored in Neon",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "REASON_NUMBER"): "data contract: reason codes stored in Neon",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "REASON_TAX_ID"): "data contract: reason codes stored in Neon",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "REASON_PARTY"): "data contract: reason codes stored in Neon",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "REASON_DATE"): "data contract: reason codes stored in Neon",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "REASON_LATE"): "data contract: reason codes stored in Neon",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "FUTURE_PAYMENT_REASON"): "data contract: reason codes stored in Neon",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "MISSING_REQUIRED_FIELDS"): "data contract: reason code read by dbt",
    ("backend/processors/attachments.py", "UNSAFE_NAME_CHARS"): "security: characters never allowed in a saved file name",
    ("backend/processors/runs.py", "SAFE_ID"): "security: id format accepted in file paths",
    ("backend/tools/mcp_host.py", "_SAFE_NAME"): "tool-name characters the model APIs accept",
    ("backend/processors/voice.py", "VOICE_ID"): "security: voice-note id format accepted in file paths",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "DBT_RULES"): "loads report settings from the dbt project",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "DBT_PROJECT"): "bootstrap: path of the bundled dbt project",
    ("mcp_servers/business/conciliacion_pagos/reconciliation.py", "REQUEST_SCHEMA_SQL"): "loads transient handoff DDL from the dbt project",
    ("mcp_servers/business/database_server.py", "WRITE_KEYWORDS"): "security: the read-only SQL validator",
    ("mcp_servers/business/database_server.py", "SAFE_NAME"): "security: identifiers accepted in generated SQL",
    ("mcp_servers/business/conciliacion_pagos/tools.py", "SQL_IDENTIFIER"): "security: identifiers accepted in generated SQL",
    ("backend/core/runtime.py", "CONFIG_DIR"): "bootstrap: where the configuration itself lives",
    ("backend/core/runtime.py", "FROZEN"): "Python runtime fact (PyInstaller sets sys.frozen)",
    ("backend/core/settings.py", "NO_WINDOW"): "Windows API flag",
    ("mcp_servers/shared/common.py", "NO_WINDOW"): "Windows API flag",
    ("mcp_servers/core/system_server.py", "UNINSTALL_KEYS"): "Windows registry locations of installed programs",
}
"""Literal module constants that stay in code on purpose — protocol facts, data contracts, security lists and the
configuration's own bootstrap — each with its reason. Everything else comes from app/config."""

MODULES_JSON = APP_DIR / "config" / "modules.json"
"""The versioned per-module configuration."""

CONFIG_RESOURCE_DIRS = ("prompts", "sql", "templates", "reports")
"""Folders of text resources under app/config (each file must be read by some module)."""

CONFIG_READERS = ("config_text", "config_json")
"""Functions that read a text resource under app/config."""


def literal_data(node: ast.AST) -> bool:
    """True for pure literal data: constants, containers of them, arithmetic of numbers, f-strings without names."""
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(literal_data(element) for element in node.elts)
    if isinstance(node, ast.Dict):
        return all(key is not None and literal_data(key) for key in node.keys) and all(literal_data(v) for v in node.values)
    if isinstance(node, ast.BinOp):
        return literal_data(node.left) and literal_data(node.right)
    if isinstance(node, ast.JoinedStr):
        return all(isinstance(part, ast.Constant) for part in node.values)
    return False


def has_text(node: ast.AST) -> bool:
    """True when the expression embeds a string literal (texts belong in app/config, not in code)."""
    return any(isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value.strip() for child in ast.walk(node))


def hardcoded_constants(path: Path) -> list[str]:
    """Module-level UPPER_CASE constants holding literal data, or text inside a computed value, outside CODE_INVARIANTS.

    Env var names (`*_ENV`) are the configuration keys themselves and stay in code."""
    relative = path.relative_to(APP_DIR).as_posix()
    found = []
    for node in parse(path).body:
        target = node.targets[0] if isinstance(node, ast.Assign) and len(node.targets) == 1 else getattr(node, "target", None)
        value = getattr(node, "value", None)
        if not isinstance(target, ast.Name) or value is None or not target.id.isupper():
            continue
        if target.id.endswith("_ENV") or (relative, target.id) in CODE_INVARIANTS:
            continue
        reads_config = any(isinstance(n, ast.Call) and dotted(n.func) in ("module_value", "dbt_score", *CONFIG_READERS) for n in ast.walk(value))
        if literal_data(value) or (has_text(value) and not reads_config):
            found.append(f"{target.id}:{node.lineno}")
    return found


def string_calls(name: str) -> list[tuple[str, ...]]:
    """Literal string arguments of every call to `name` in the production layers."""
    found = []
    for path in production_files():
        for node in ast.walk(parse(path)):
            if isinstance(node, ast.Call) and dotted(node.func) == name and node.args \
                    and all(isinstance(arg, ast.Constant) and isinstance(arg.value, str) for arg in node.args):
                found.append(tuple(arg.value for arg in node.args))
    return found


@pytest.mark.parametrize("path", production_files(), ids=lambda p: str(p.relative_to(APP_DIR)))
def test_no_hardcoded_values_in_modules(path):
    """Owner rule (2026-11-12): every value a module uses — numbers, texts, lists, mappings, URLs, styles, prompts, SQL —
    comes from app/config (modules.json, prompts/, sql/, templates/, reports/, i18n.json) or autopilot.env; only the
    documented CODE_INVARIANTS and env var names stay as literals."""
    offenders = hardcoded_constants(path)
    assert not offenders, f"{path.name}: move to app/config (module_value / config_text / config_json): {offenders}"


def test_modules_json_and_the_code_agree():
    """Every module_value() reference exists in modules.json and every key in modules.json is used by some module."""
    table = json.loads(MODULES_JSON.read_text(encoding="utf-8"))
    keys = {(section, key) for section, values in table.items() for key in values}
    for path in MODULES_JSON.parent.glob("use_cases/*/modules.json"):
        case = json.loads(path.read_text(encoding="utf-8"))
        keys.update((section, key) for section, values in case.items() for key in values)
    used = set(string_calls("module_value"))
    assert used - keys == set(), f"referenced but missing in modules.json: {sorted(used - keys)}"
    assert keys - used == set(), f"in modules.json but unused: {sorted(keys - used)}"


def test_config_resources_exist_and_are_used():
    """Every config_text/config_json resource exists, and every prompt, SQL, template and report file is read by some module."""
    used = {args[0] for reader in CONFIG_READERS for args in string_calls(reader)}
    missing = [resource for resource in used if not (APP_DIR / "config" / resource).is_file()]
    assert not missing, f"missing config resources: {missing}"
    files = {path.relative_to(APP_DIR / "config").as_posix() for folder in CONFIG_RESOURCE_DIRS
             for path in (APP_DIR / "config" / folder).rglob("*") if path.is_file()}
    assert files - used == set(), f"config resources nobody reads: {sorted(files - used)}"


def test_code_invariants_are_still_in_the_code():
    """Every documented invariant still exists (a stale exception would hide a new literal)."""
    for (relative, name), reason in CODE_INVARIANTS.items():
        assert any(isinstance(n, (ast.Assign, ast.AnnAssign)) and name in {getattr(t, "id", "") for t in getattr(n, "targets", [getattr(n, "target", None)])}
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


def test_shared_document_modules_are_independent_of_process_packages():
    """Only the MCP entry point composes shared document tools with business processes."""
    business = APP_DIR / "mcp_servers" / "business"
    cases = {path.parent.name for path in business.glob("*/__init__.py")}
    for path in business.glob("*.py"):
        if path.name == "documents_server.py":
            continue
        for node in ast.walk(parse(path)):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                parts = set((getattr(node, "module", "") or "").split("."))
                for alias in node.names:
                    parts.update(alias.name.split("."))
                assert not parts & cases, f"{path.name} imports a process at line {node.lineno}"
