"""Claude Code plugin hooks on catalog repos: the cue and the Stop check follow the owner mode,
and a subagent never writes. The catalog cases run the real resolver against the Phase 3 fixture."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from nexus_memory.transport.codex import AUTONOMOUS_CUE, RECALL_ONLY_CUE, SESSION_CUE

ROOT = Path(__file__).parents[2]
HOOKS = ROOT / "integrations" / "claude-plugin" / "hooks"
SCOPE_BIN = ROOT / "integrations" / "project_scope"
LAUNCHER = SCOPE_BIN / "launcher.py"
FIXTURE = ROOT / "tools" / "phase3_fixture.py"


def guard(event) -> dict:
    data = event if isinstance(event, str) else json.dumps(event)
    out = subprocess.run([sys.executable, "-I", str(HOOKS / "subagent_guard.py")], input=data,
                         capture_output=True, text=True, check=True, timeout=10).stdout
    return json.loads(out) if out.strip() else {}


def denied(result: dict) -> bool:
    return result.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


@pytest.mark.parametrize("tool", ["record", "revise", "forget", "curate", "correct", "something_new"])
def test_a_subagent_cannot_call_a_write_or_unknown_nexus_tool(tool: str) -> None:
    event = {"hook_event_name": "PreToolUse", "tool_name": f"mcp__nexus-memory__{tool}", "tool_input": {},
             "agent_id": "a1b2", "agent_type": "general-purpose", "session_id": "s", "cwd": "/x"}
    assert denied(guard(event))
    main_thread = {k: v for k, v in event.items() if k not in ("agent_id", "agent_type")}
    assert guard(main_thread) == {}
    # A session started with --agent has agent_type but no agent_id on its main thread.
    assert guard({**main_thread, "agent_type": "reviewer"}) == {}


@pytest.mark.parametrize("tool", ["get", "search", "history", "status", "spaces", "recall", "read_pack"])
def test_a_subagent_may_read(tool: str) -> None:
    assert guard({"tool_name": f"mcp__nexus-memory__{tool}", "agent_id": "a1b2"}) == {}


@pytest.mark.parametrize("raw", ["", "not json", "[]", '{"agent_id": "a"}'])
def test_unreadable_guard_input_is_refused(raw: str) -> None:
    assert denied(guard(raw))


def test_the_recall_only_cue_is_the_engines_text() -> None:
    from importlib.util import module_from_spec, spec_from_file_location
    spec = spec_from_file_location("nexus_claude_session_start", HOOKS / "session_start.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    assert module.RECALL_ONLY_CUE == RECALL_ONLY_CUE
    # `disable` turns the catalog off before the registry refuses the repo, so a hook can meet an
    # "off" row in between. It says nothing then, as it does once the registry refuses.
    assert module.cue_for("off") is None and module.cue_for(None) is None


@pytest.fixture(scope="module")
def catalog(tmp_path_factory) -> dict:
    base = tmp_path_factory.mktemp("catalog") / "f"
    result = subprocess.run([sys.executable, "-I", str(FIXTURE), "create", str(base)], capture_output=True,
                            text=True, check=False, timeout=300)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def launcher(record: dict, *args: str) -> None:
    subprocess.run([sys.executable, "-I", str(LAUNCHER), *args], check=True, capture_output=True,
                   env={"HOME": record["home"], "PATH": "/usr/bin:/bin"})


def hook(record: dict, name: str, event: dict, **env: str) -> dict:
    environment = {k: v for k, v in os.environ.items()
                   if k not in ("NEXUS_SCOPE_BIN", "NEXUS_SCOPE_HOME", "NEXUS_CAPTURE_POLICY", "CLAUDE_PROJECT_DIR")}
    environment.update({"NEXUS_SCOPE_BIN": str(SCOPE_BIN), "NEXUS_SCOPE_HOME": record["home"], **env})
    out = subprocess.run([sys.executable, "-I", str(HOOKS / name)], input=json.dumps(event), capture_output=True,
                         text=True, check=True, env=environment, timeout=20).stdout
    return json.loads(out) if out.strip() else {}


def cue(record: dict, repo: str, **env: str) -> str | None:
    out = hook(record, "session_start.py", {"cwd": record["repos"][repo], "session_id": "s"}, **env)
    return out.get("hookSpecificOutput", {}).get("additionalContext")


def editing_stop(record: dict, repo: str, session: str) -> dict:
    transcript = Path(record["base"]) / f"{session}.jsonl"
    entries = [{"type": "user", "uuid": "p1", "message": {"role": "user", "content": "Fix the cache key"}},
               {"type": "assistant", "uuid": "a1", "message": {"role": "assistant", "content": [
                   {"type": "tool_use", "id": "a1", "name": "Edit", "input": {}}]}}]
    transcript.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return hook(record, "stop.py", {"session_id": session, "transcript_path": str(transcript),
                                    "cwd": record["repos"][repo], "stop_hook_active": False})


def test_catalog_hooks_follow_the_owner_mode(catalog: dict) -> None:
    # Created and left at recall only: say so, and never ask for a save.
    assert cue(catalog, "a") == RECALL_ONLY_CUE
    assert cue(catalog, "b") == RECALL_ONLY_CUE
    assert editing_stop(catalog, "a", "s-recall") == {}
    launcher(catalog, "mode", catalog["repos"]["a"], "maintain")
    try:
        assert cue(catalog, "a") == AUTONOMOUS_CUE
        assert cue(catalog, "a", NEXUS_CAPTURE_POLICY="explicit") == SESSION_CUE
        assert cue(catalog, "b") == RECALL_ONLY_CUE      # the other repo keeps its own mode
        nudge = editing_stop(catalog, "a", "s-maintain")
        assert nudge.get("decision") == "block" and "NO_MEMORY" in nudge["reason"]
        assert editing_stop(catalog, "a", "s-maintain") == {}   # once per prompt still holds
        assert editing_stop(catalog, "b", "s-other") == {}
    finally:
        launcher(catalog, "mode", catalog["repos"]["a"], "recall")
    assert cue(catalog, "a") == RECALL_ONLY_CUE


def test_a_disabled_catalog_repo_is_silent(catalog: dict) -> None:
    launcher(catalog, "disable", catalog["repos"]["b"])
    try:
        assert cue(catalog, "b") is None
        assert editing_stop(catalog, "b", "s-off") == {}
    finally:
        launcher(catalog, "enable", catalog["repos"]["b"])
    assert cue(catalog, "b") == RECALL_ONLY_CUE


def test_an_unreadable_catalog_counts_as_recall_only(catalog: dict, tmp_path: Path) -> None:
    sys.path.insert(0, str(HOOKS))
    try:
        import scope
    finally:
        sys.path.remove(str(HOOKS))
    from types import SimpleNamespace
    missing = SimpleNamespace(id="p", catalog=tmp_path / "absent.sqlite3")
    assert scope.ceiling(missing) == "recall"
    assert scope.ceiling(SimpleNamespace(catalog=None)) == "legacy"
