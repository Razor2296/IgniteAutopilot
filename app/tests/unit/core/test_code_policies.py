"""Code-quality ratchet: logger in every module, docstrings everywhere, constants documented, no print()."""

import ast
import logging
from pathlib import Path

import pytest

logger = logging.getLogger(__name__)

APP_DIR = Path(__file__).resolve().parents[3]
"""The `app/` folder under test."""

LAYERS = ("backend", "server", "mcp_servers", "tests")
"""Python packages covered by the policies (plus launcher.py)."""


def python_files() -> list[Path]:
    """Return every Python module of the covered layers."""
    files = [APP_DIR / "launcher.py"]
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
    """Module-level UPPER_CASE constants are followed by an attribute docstring."""
    tree = parse(path)
    missing = []
    for index, node in enumerate(tree.body):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if name.isupper() and not name.startswith("_"):
                following = tree.body[index + 1] if index + 1 < len(tree.body) else None
                documented = isinstance(following, ast.Expr) and isinstance(getattr(following, "value", None), ast.Constant) and isinstance(following.value.value, str)
                if not documented:
                    missing.append(name)
    assert not missing, f"{path.name} undocumented constants: {missing}"
