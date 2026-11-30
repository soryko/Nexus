"""Codex on catalog repos, launched exactly as docs/codex-desktop.md configures it: the project
launcher's `codex` host, over MCP stdio, against the Phase 3 gate fixture. No model is called."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import anyio
import pytest
from mcp import Client, StdioServerParameters

from nexus_memory.transport.codex import RECALL_ONLY_CUE

ROOT = Path(__file__).parents[2]
LAUNCHER = ROOT / "integrations" / "project_scope" / "launcher.py"
FIXTURE = ROOT / "tools" / "phase3_fixture.py"
RUNTIME = Path(sys.executable).with_name("nexus-memory")


@pytest.fixture(scope="module")
def record(tmp_path_factory) -> dict:
    base = tmp_path_factory.mktemp("codex") / "f"
    result = subprocess.run([sys.executable, "-I", str(FIXTURE), "create", str(base)], capture_output=True,
                            text=True, check=False, timeout=300)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def codex(record: dict, repo: str) -> StdioServerParameters:
    checkout = record["repos"][repo]
    return StdioServerParameters(command=sys.executable, args=[
        "-I", str(LAUNCHER), "codex", str(RUNTIME), "--expected-project", checkout,
    ], cwd=checkout, env={"HOME": record["home"], "PATH": "/usr/bin:/bin", "PWD": checkout})


def mode(record: dict, repo: str, value: str) -> None:
    subprocess.run([sys.executable, "-I", str(LAUNCHER), "mode", record["repos"][repo], value], check=True,
                   capture_output=True, env={"HOME": record["home"], "PATH": "/usr/bin:/bin"})


def grants(record: dict) -> list[Path]:
    return sorted((Path(record["home"])).rglob("sessions/*.grant"))


async def session(record: dict, repo: str, *, write: bool) -> dict:
    checkout = record["repos"][repo]
    hook = {"cwd": checkout, "session_id": f"codex-{repo}"}
    async with Client(codex(record, repo)) as client:
        start = (await client.call_tool("codex_session_start", hook)).structured_content
        recall = (await client.call_tool("codex_recall", {**hook, "prompt": record["token"]})).structured_content
        found = json.loads((await client.call_tool("search", {"query": record["token"]})).content[0].text)
        saved = None
        if write:
            saved = await client.call_tool("record", {"content": f"Codex {repo} write probe {record['token']}x",
                                                      "kind": "decision", "idempotency_key": f"codex-{repo}-probe"})
    return {"cue": (start or {}).get("hookSpecificOutput", {}).get("additionalContext"),
            "recall": (recall or {}).get("hookSpecificOutput", {}).get("additionalContext", ""),
            "hits": [h["memory_id"] for h in found["hits"]], "saved": saved}


def test_recall_only_codex_sees_its_own_record_and_cannot_write(record: dict) -> None:
    a = anyio.run(lambda: session(record, "a", write=True))
    assert a["cue"] == RECALL_ONLY_CUE
    assert record["memory_id"] in a["recall"] and record["content"] not in a["recall"]
    assert a["hits"] == [record["memory_id"]]
    assert a["saved"].is_error
    b = anyio.run(lambda: session(record, "b", write=False))
    assert b["cue"] == RECALL_ONLY_CUE
    assert b["recall"] == "" and b["hits"] == []
    assert grants(record) == []   # each launch consumed its one-time grant


def test_maintain_codex_writes_into_its_own_repo_only(record: dict) -> None:
    mode(record, "a", "maintain")
    try:
        a = anyio.run(lambda: session(record, "a", write=True))
    finally:
        mode(record, "a", "recall")
    assert a["cue"] != RECALL_ONLY_CUE
    assert not a["saved"].is_error, a["saved"]
    b = anyio.run(lambda: session(record, "b", write=False))
    assert b["hits"] == [] and b["recall"] == ""


def test_the_documented_config_is_the_tested_launch() -> None:
    import re
    import tomllib
    doc = (ROOT / "docs" / "codex-desktop.md").read_text()
    blocks = [tomllib.loads(b) for b in re.findall(r"```toml\n(.*?)```", doc, re.S)]
    catalog, = [b for b in blocks if "launcher.py" in json.dumps(b)]
    server = catalog["mcp_servers"]["nexus_memory"]
    args = server["args"]
    assert args[0] == "-I" and args[1].endswith("/launcher.py") and args[2] == "codex"
    assert args[3].endswith("/nexus-memory") and args[4:5] == ["--expected-project"] and len(args) == 6
    assert server["required"] is False
    hooks, = [b for b in blocks if "hooks" in b]
    recall, = hooks["hooks"]["UserPromptSubmit"][0]["hooks"]
    assert (recall["tool"], recall["timeout"]) == ("codex_recall", 4)
    assert all(h["timeout"] <= 4 for groups in hooks["hooks"].values() for g in groups for h in g["hooks"])
