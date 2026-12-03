"""NEXUS_SCOPE_HOME moves the private Nexus storage (registry and catalog) for a disposable profile, and
leaves HOME alone. Antigravity has no profile switch, so this is how a real agy run reaches a throwaway
fixture: HOME stays the owner's (macOS finds the login keychain through it)."""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[2]
HOOK = ROOT / "integrations" / "antigravity-plugin" / "scripts" / "hooks.py"
FIXTURE = ROOT / "tools" / "phase3_fixture.py"


def scope_module():
    spec = importlib.util.spec_from_file_location(
        "scope_home_probe", ROOT / "integrations" / "antigravity-plugin" / "scripts" / "project_scope.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module          # dataclasses look their module up while the class is built
    spec.loader.exec_module(module)
    return module


def test_the_override_moves_the_base_and_never_home(tmp_path, monkeypatch):
    scope = scope_module()
    home, disposable = tmp_path / "home", tmp_path / "disposable"
    home.mkdir()
    disposable.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("NEXUS_SCOPE_HOME", raising=False)
    assert scope.nexus_home() == home.resolve()
    monkeypatch.setenv("NEXUS_SCOPE_HOME", "")
    assert scope.nexus_home() == home.resolve()                  # empty means unset
    monkeypatch.setenv("NEXUS_SCOPE_HOME", str(disposable))
    base = scope.private_base(create=True)
    assert base == disposable.resolve() / ".local/share/nexus-memory/project-scopes-v1"
    assert os.environ["HOME"] == str(home)                        # HOME is never rewritten
    assert list(home.iterdir()) == []                             # and nothing lands under it


def test_the_runtime_imports_the_current_scope_module():
    """The wheel force-includes the project_scope shim as a top-level module, so an editable venv keeps
    an old copy until it is reinstalled. Resync on failure:
    `uv sync --reinstall-package nexus-memory --group atlas-ui`. The shim must resolve to this
    checkout's implementation, so the admin tool runs the same code the hooks do."""
    import project_scope
    assert Path(project_scope.__file__).resolve() == (ROOT / "src/nexus_memory/project_scope.py").resolve()


@pytest.mark.parametrize("value", ["relative/home", "/nonexistent/nexus-scope-home"])
def test_a_bad_override_is_refused(monkeypatch, value):
    scope = scope_module()
    monkeypatch.setenv("NEXUS_SCOPE_HOME", value)
    with pytest.raises((scope.ScopeError, OSError)):
        scope.private_base()


def test_a_real_hook_reaches_the_fixture_only_through_the_override(tmp_path):
    created = subprocess.run([sys.executable, "-I", str(FIXTURE), "create", str(tmp_path / "f")],
                             capture_output=True, text=True, check=False, timeout=300)
    assert created.returncode == 0, created.stderr
    record = json.loads(created.stdout)
    owner_home = tmp_path / "owner-home"     # stands in for the owner's real home: no Nexus in it
    owner_home.mkdir()
    payload = json.dumps({"workspacePaths": [record["repos"]["a"]], "conversationId": "scope-home",
                          "lastUserInput": f"What did we decide about {record['token']}?"})

    def recall(extra: dict) -> str:
        out = subprocess.run([sys.executable, "-I", str(HOOK), "recall"], input=payload, text=True,
                             capture_output=True, check=True, timeout=60,
                             env={"HOME": str(owner_home), "PATH": "/usr/bin:/bin", **extra}).stdout
        return " ".join(step.get("ephemeralMessage", "") for step in json.loads(out or "{}").get("injectSteps", []))

    assert f"(id: {record['memory_id']})" in recall({"NEXUS_SCOPE_HOME": record["home"]})
    assert record["memory_id"] not in recall({})                 # control: the owner's home has no fixture
    assert not (owner_home / ".local").exists()                   # the override wrote nothing under HOME
