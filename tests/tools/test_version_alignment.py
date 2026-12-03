"""Ensure package and plugin manifest versions remain aligned."""
from __future__ import annotations

import json
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_package_and_plugin_versions_are_aligned() -> None:
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    pkg_version = pyproject["project"]["version"]

    agy_plugin = json.loads((REPO_ROOT / "integrations/antigravity-plugin/plugin.json").read_text(encoding="utf-8"))
    claude_plugin = json.loads((REPO_ROOT / "integrations/claude-plugin/.claude-plugin/plugin.json").read_text(encoding="utf-8"))

    assert isinstance(pkg_version, str) and pkg_version
    assert agy_plugin["version"] == pkg_version
    assert claude_plugin["version"] == pkg_version
