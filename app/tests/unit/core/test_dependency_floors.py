"""Dependency security floors (same rules as Ignite Chat): patched minimums, platform-scoped caps, no PyPDF2."""

import logging
import re
from pathlib import Path

import pytest

logger = logging.getLogger(__name__)

REPO_DIR = Path(__file__).resolve().parents[4]
"""Repository root (holds the requirements files)."""

APP_DIR = REPO_DIR / "app"
"""The `app/` folder."""

REQUIREMENT_FILES = ("requirements.txt", "requirements-server.txt")
"""Every pip requirements file (desktop + portable engine / container)."""


def requirement_lines(name: str) -> list[str]:
    """Non-comment, non-include requirement lines of a requirements file."""
    text = (REPO_DIR / name).read_text(encoding="utf-8")
    return [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith(("#", "-r"))]


def test_cryptography_floor_and_arm64_scoped_cap():
    """cryptography needs the patched release; the <47 cap (no ARM64 wheels above 46) applies only on ARM64."""
    crypto = [ln for ln in requirement_lines("requirements-server.txt") if ln.lower().startswith("cryptography")]
    assert any(">=50.0.2" in ln and 'platform_machine != "ARM64"' in ln for ln in crypto)
    assert all('platform_machine == "ARM64"' in ln for ln in crypto if "<47" in ln)


@pytest.mark.parametrize("name", REQUIREMENT_FILES)
def test_patched_minimums_and_no_pypdf2(name):
    """pypdf has the patched floor and the deprecated, vulnerable PyPDF2 never comes back."""
    lowered = [ln.lower() for ln in requirement_lines(name)]
    assert not any(ln.startswith("pypdf2") for ln in lowered)
    assert all(">=6.21.2" in ln for ln in lowered if ln.startswith("pypdf"))
    logger.info("%s floors OK", name)


def test_desktop_requirements_include_the_engine():
    """The desktop requirements extend the portable engine instead of duplicating it."""
    text = (REPO_DIR / "requirements.txt").read_text(encoding="utf-8")
    assert "-r requirements-server.txt" in text


def test_app_code_never_imports_pypdf2():
    """Application code reads PDFs with pypdf only."""
    offenders = [str(p.relative_to(APP_DIR)) for p in APP_DIR.rglob("*.py") if re.search(r"^\s*(import|from) PyPDF2", p.read_text(encoding="utf-8"), re.M)]
    assert not offenders
