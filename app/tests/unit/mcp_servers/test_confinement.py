"""Workspace confinement: tools may only touch paths inside the configured roots."""

import logging

import pytest

from mcp_servers.shared.common import AccessDenied, confine

logger = logging.getLogger(__name__)


def test_paths_inside_root_are_allowed(tmp_path):
    """Files and the root itself resolve normally."""
    root = tmp_path / "work"
    (root / "src").mkdir(parents=True)
    assert confine(str(root / "src" / "a.py"), [root.resolve()]) == (root / "src" / "a.py").resolve()
    assert confine(str(root), [root.resolve()]) == root.resolve()


def test_traversal_and_outside_paths_are_denied(tmp_path):
    """`..` escapes and unrelated folders raise AccessDenied with a readable message."""
    root = tmp_path / "work"
    root.mkdir()
    with pytest.raises(AccessDenied):
        confine(str(root / ".." / "secret.txt"), [root.resolve()])
    with pytest.raises(AccessDenied) as info:
        confine("C:/Windows/win.ini", [root.resolve()])
    assert "outside the allowed folders" in str(info.value)


def test_sibling_prefix_is_not_inside(tmp_path):
    """`work-evil` must not pass as inside `work` (no string-prefix matching)."""
    root = tmp_path / "work"
    evil = tmp_path / "work-evil"
    root.mkdir()
    evil.mkdir()
    with pytest.raises(AccessDenied):
        confine(str(evil / "x.txt"), [root.resolve()])


def test_no_roots_denies_everything(tmp_path):
    """Without roots nothing is reachable."""
    with pytest.raises(AccessDenied):
        confine(str(tmp_path), [])
