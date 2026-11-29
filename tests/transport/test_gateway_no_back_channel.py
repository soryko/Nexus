"""A client that declares roots on a channel that cannot carry roots/list is admitted through the lease.

agy CLI 1.5.17 speaks MCP 2026-07-28: it declares the roots capability, but that protocol forbids
server-initiated requests, so the SDK raises NoBackChannelError on roots/list (R4 probe, 29 Nov,
traced by NEXUS_GATEWAY_TRACE). Before this fix every call failed closed and the hook's lease was
never read. A roots reply that fails on a channel that can carry it must still refuse."""
from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest
from mcp.shared.exceptions import NoBackChannelError

from test_antigravity_plugin import CONV_META, PLUGIN_ROOT, _git, _load_script_module


class ModernSession:
    """Declares roots, but its channel cannot deliver a server-initiated request."""

    can_send_request = False

    def check_client_capability(self, _cap) -> bool:
        return True

    async def list_roots(self):
        raise NoBackChannelError("roots/list")


class FailingRootsSession(ModernSession):
    """Declares roots on a channel that can carry roots/list, and the reply fails."""

    can_send_request = True

    async def list_roots(self):
        raise RuntimeError("roots reply failed")


async def admit(_ctx):
    return "admitted"


def ctx(session, tool: str):
    return SimpleNamespace(method="tools/call", session=session, params=SimpleNamespace(meta=CONV_META, name=tool))


def lease(repo: Path, tool: str) -> dict:
    return {"conversationId": CONV_META["antigravity.google/conversation_id"], "workspacePaths": [str(repo)],
            "toolCall": {"id": f"tc-{tool}", "name": "call_mcp_tool",
                         "args": {"ServerName": json.dumps("nexus-memory_nexus-memory"), "ToolName": json.dumps(tool)}}}


@pytest.fixture
def plugin(tmp_path, monkeypatch):
    previous = os.umask(0o077)
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PLUGIN_ROOT", str(PLUGIN_ROOT))
    for name in ("NEXUS_SCOPE_HOME", "NEXUS_AGY_LEASE_FILE", "NEXUS_GATEWAY_TRACE"):
        monkeypatch.delenv(name, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    repo = repo.resolve()
    scope = _load_script_module("project_scope")
    if scope.identity(repo / ".git")["birth_time"] is None:          # Linux has no birth time
        real = scope.identity
        monkeypatch.setattr(scope, "identity", lambda path: {**real(path), "birth_time": 445566.5})
    scope.enroll(repo)
    yield SimpleNamespace(repo=repo, gw=_load_script_module("mcp_gateway"), hooks=_load_script_module("hooks"))
    os.umask(previous)


def test_no_back_channel_is_admitted_through_the_hook_lease(plugin):
    guard = plugin.gw.GuardedService(None)

    async def run():
        status = await guard.authorize(ctx(ModernSession(), "status"), admit)      # no lease yet
        assert status.is_error is False and status.structured_content["scope_state"] == "host_missing_roots"
        search = await guard.authorize(ctx(ModernSession(), "search"), admit)
        assert search.is_error and "project_scope_unavailable" in search.content[0].text
        assert plugin.hooks.pre_tool(lease(plugin.repo, "get")) == {"decision": "allow"}
        assert await guard.authorize(ctx(ModernSession(), "get"), admit) == "admitted"
        assert guard.project.checkout == plugin.repo

    anyio.run(run)


def test_a_failed_roots_reply_on_a_working_channel_still_refuses(plugin):
    guard = plugin.gw.GuardedService(None)

    async def run():
        assert plugin.hooks.pre_tool(lease(plugin.repo, "get")) == {"decision": "allow"}
        refused = await guard.authorize(ctx(FailingRootsSession(), "get"), admit)
        assert refused.is_error and "project_scope_unavailable" in refused.content[0].text

    anyio.run(run)
