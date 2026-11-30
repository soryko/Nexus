"""NEXUS_GATEWAY_TRACE records why the Antigravity gateway refused a call, for a real-host probe.

R4 (29 Nov) saw agy refuse every call with the same plain project_scope_unavailable, which several
admission failures share. The trace names the branch: roots capability, the roots reply, the lease.
It must stay silent unless set to an absolute path, and never carry tool arguments."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from test_antigravity_plugin import CONV_META, PLUGIN_ROOT, _load_script_module

SECRET = "argument-text-that-must-not-be-traced"


class RootsSession:
    """A client that advertises roots, then fails or stalls on roots/list, as agy -p appears to."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.client_params = SimpleNamespace(client_info=SimpleNamespace(name="probe-host", version="9.9"))

    def check_client_capability(self, _cap) -> bool:
        return self.mode != "no-roots"

    async def list_roots(self):
        if self.mode == "hang":
            await anyio.sleep(10)
        raise RuntimeError("roots not supported")


def call(gw, mode: str, tool: str = "search"):
    guard = gw.GuardedService(None)
    ctx = SimpleNamespace(method="tools/call", session=RootsSession(mode),
                          params=SimpleNamespace(meta=CONV_META, name=tool, arguments={"query": SECRET}))

    async def run():
        return await guard.authorize(ctx, lambda _ctx: None)

    return anyio.run(run)


@pytest.fixture
def gw(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PLUGIN_ROOT", str(PLUGIN_ROOT))
    monkeypatch.delenv("NEXUS_SCOPE_HOME", raising=False)
    monkeypatch.delenv("NEXUS_AGY_LEASE_FILE", raising=False)
    return _load_script_module("mcp_gateway")


def lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.mark.parametrize("mode, roots", [("error", "RuntimeError"), ("hang", "TimeoutError")])
def test_a_failed_roots_reply_is_named(gw, tmp_path, monkeypatch, mode, roots):
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setenv("NEXUS_GATEWAY_TRACE", str(trace))
    result = call(gw, mode)
    assert result.is_error and "project_scope_unavailable" in result.content[0].text   # behaviour unchanged
    [entry] = lines(trace)
    assert entry["event"] == "refused" and entry["tool"] == "search"
    assert entry["has_roots_cap"] is True and entry["roots"] == roots and entry["error_type"] == roots
    assert entry["client"] == "probe-host" and entry["client_version"] == "9.9"
    assert entry["meta_keys"] == sorted(CONV_META)
    assert SECRET not in trace.read_text()
    assert trace.stat().st_mode & 0o777 == 0o600


def test_a_roots_less_client_shows_the_lease_outcome(gw, tmp_path, monkeypatch):
    trace = tmp_path / "trace.jsonl"
    monkeypatch.setenv("NEXUS_GATEWAY_TRACE", str(trace))
    assert call(gw, "no-roots").is_error
    [entry] = lines(trace)
    assert entry["has_roots_cap"] is False and entry["lease"] == "missing" and "roots" not in entry


@pytest.mark.parametrize("value", [None, "relative/trace.jsonl"])
def test_the_trace_is_silent_unless_set_to_an_absolute_path(gw, tmp_path, monkeypatch, value):
    monkeypatch.chdir(tmp_path)
    if value is None:
        monkeypatch.delenv("NEXUS_GATEWAY_TRACE", raising=False)
    else:
        monkeypatch.setenv("NEXUS_GATEWAY_TRACE", value)
    assert call(gw, "error").is_error
    assert list(tmp_path.rglob("*.jsonl")) == []
