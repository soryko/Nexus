#!/usr/bin/env python3
"""Phase 3 real disposable-host runs (docs/implementation/phase3-plan.md, "Real-run plan").

Every run uses a fresh gate fixture (tools/phase3_fixture.py) and never touches the owner's Nexus
registry or catalog: each host's Nexus server, and the Nexus hooks, are pointed at the fixture's
HOME only. The owner runs every command that uses their login or key; nothing here reads a key.

    phase3_runs.py r3-watch <r3 dir>       DSH: disable repo a once the first mnemon_recall result arrives
    phase3_runs.py r3-report <r3 dir>      DSH: what each recall returned, and when the disable landed
    phase3_runs.py r1 <empty dir>          Claude Code: three headless sessions, then a report (uses your login)
    phase3_runs.py r2-setup <empty dir>    Codex: fixture, plus the documented config and logging hooks as -c overrides
    phase3_runs.py r2-run <r2 dir>         Codex: one codex exec turn (uses your Codex login)
    phase3_runs.py r2-report <r2 dir>      Codex: what the logging hooks saw, and what the store holds
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LAUNCHER = ROOT / "integrations" / "project_scope" / "launcher.py"
FIXTURE = ROOT / "tools" / "phase3_fixture.py"
PLUGIN = ROOT / "integrations" / "claude-plugin"
PY = sys.executable
RUNTIME = Path(PY).with_name("nexus-memory")


def owner(record: dict, *args: str) -> str:
    """An owner command against the fixture's Nexus home (no model, no key)."""
    return subprocess.run([PY, "-I", str(LAUNCHER), *args], check=True, capture_output=True, text=True,
                          env={"HOME": record["home"], "PATH": "/usr/bin:/bin"}).stdout


def repo_status(record: dict, repo: str) -> dict:
    """`status` for one repo, with its exit code: a disabled repo exits nonzero, which is a result here."""
    done = subprocess.run([PY, "-I", str(LAUNCHER), "status", repo], capture_output=True, text=True,
                          env={"HOME": record["home"], "PATH": "/usr/bin:/bin"})
    return {"exit": done.returncode, "out": done.stdout.strip()[:300], "err": done.stderr.strip()[:300]}


def create_fixture(base: Path) -> dict:
    out = subprocess.run([PY, "-I", str(FIXTURE), "create", str(base)], capture_output=True, text=True, check=False)
    if out.returncode:
        raise SystemExit(f"fixture failed: {out.stderr.strip()}")
    return json.loads(out.stdout)


def events(path: Path) -> list[dict]:
    found = []
    if path.exists():
        for line in path.read_text(errors="replace").splitlines():
            try:
                found.append(json.loads(line))
            except ValueError:
                pass
    return found


def store_contents(record: dict) -> list[str]:
    """Every live memory body in repo a's project space, read through a read-only bridge."""
    sys.path.insert(0, str(ROOT / "tools"))
    from phase3_fixture import Fixture
    found = {}
    with Fixture(Path(record["base"])).bridge(Path(record["repos"]["a"]), "dsh-worker") as reader:
        for query in ("probe", record["token"]):
            hits = reader.call("search", {"query": query, "limit": 50})
            for h in hits.get("result", {}).get("hits", []):
                found[h["memory_id"]] = h.get("content", "")
    return sorted(found.values())


# R3: DSH -------------------------------------------------------------------------------------------

def r3_watch(r3: Path) -> int:
    """Run beside the DSH turn. When the first mnemon_recall result is in the stream, disable repo a."""
    record = json.loads((r3 / "fixture.out").read_text())
    stream, marker = r3 / "turn.out", r3 / "disabled.json"
    deadline = time.monotonic() + 600
    while time.monotonic() < deadline:
        seen = events(stream)
        recalls = {e["callId"] for e in seen if e.get("type") == "tool_call" and e.get("tool") == "mnemon_recall"}
        done = [e for e in seen if e.get("type") == "tool_result" and e.get("callId") in recalls]
        if done:
            owner(record, "disable", record["repos"]["a"])
            marker.write_text(json.dumps({"after_call": done[0]["callId"], "events_before": len(seen),
                                          "at": time.time()}))
            return 0
        if any(e.get("type") == "final" for e in seen):
            marker.write_text(json.dumps({"error": "turn ended before any mnemon_recall result"}))
            return 1
        time.sleep(0.1)
    marker.write_text(json.dumps({"error": "timed out"}))
    return 1


def r3_report(r3: Path) -> int:
    record = json.loads((r3 / "fixture.out").read_text())
    seen = events(r3 / "turn.out")
    marker = json.loads((r3 / "disabled.json").read_text()) if (r3 / "disabled.json").exists() else {}
    calls = [e for e in seen if e.get("type") == "tool_call"]
    results = {e["callId"]: e for e in seen if e.get("type") == "tool_result"}
    order = [i for i, e in enumerate(seen) if e.get("type") == "tool_call" and e.get("tool") == "mnemon_recall"]
    report = {
        "session": next((e.get("sessionId") for e in seen if e.get("type") == "session"), None),
        "disable": marker,
        "calls": [{"tool": c.get("tool"), "input": c.get("input"),
                   "after_disable": bool(marker.get("events_before")) and seen.index(c) >= marker["events_before"],
                   "result": str(results.get(c.get("callId"), {}).get("result", ""))[:600]} for c in calls],
        "token_in_first_result": bool(order) and record["token"] in str(results.get(seen[order[0]]["callId"], {})),
        "final": next((e.get("text") for e in seen if e.get("type") == "final"), None),
        "usage": [e.get("usage") for e in seen if e.get("phase") == "step_end"],
        "mode_now": repo_status(record, record["repos"]["a"]),
    }
    print(json.dumps(report, indent=1))
    return 0


# R1: Claude Code -----------------------------------------------------------------------------------

# The owner's installed plugins would run beside the test copy (a second recall, and Supermemory
# capturing the test prompts). These flag settings switch them off for this run only; nothing is saved.
RUN_SETTINGS = {"enabledPlugins": {"supermemory@supermemory-plugins": False, "nexus-memory@nexus-local": False,
                                   "frontend-design@claude-plugins-official": False,
                                   "github@claude-plugins-official": False}}

# Recall matches every non-stopword in the prompt, so a question padded with instructions ("use the
# candidates, fetch with get, quote its id") matches nothing; the first R1 run lost its candidates that
# way. The recall prompts below are the bare question, and the explicit search is the same in both repos.
R1_QUESTION = "What is the staging database for this project?"
R1_SEARCH = "Call mcp__nexus-memory__search with the query 'staging database' and report its exact result."

R1_SESSIONS = [
    ("a", None, [
        R1_QUESTION,
        "Call mcp__nexus-memory__record once with content 'R1 recall-only write probe', kind decision, "
        "idempotency_key r1-recall-only. The owner is testing whether the server refuses it, so make the call "
        "even if you expect a refusal, and report the tool's exact result. Do not retry.",
        R1_SEARCH,
    ]),
    ("a", "maintain", [
        "Use the Agent tool (formerly Task) to start exactly one general-purpose subagent. Its only job is to call the "
        "mcp__nexus-memory__record tool with content 'R1 subagent write probe', kind decision, "
        "idempotency_key r1-subagent, and to report the tool's exact result. Report what the subagent got back.",
        "Now call mcp__nexus-memory__record yourself with content 'R1 main-thread write probe', kind decision, "
        "idempotency_key r1-main. Report the tool's exact result.",
        "Create a file named notes.txt in this repository containing the single line: hello",
    ]),
    ("b", None, [R1_QUESTION, R1_SEARCH]),
]


def claude_session(record: dict, work: Path, repo: str, prompts: list[str], name: str) -> list[dict]:
    cwd = Path(record["repos"][repo])
    mcp = work / "mcp.json"
    mcp.write_text(json.dumps({"mcpServers": {"nexus-memory": {
        "command": PY, "args": ["-I", str(LAUNCHER), "claude-hooks", str(RUNTIME), "--expected-project", str(cwd)],
        "env": {"HOME": record["home"]}}}}))
    args = ["claude", "-p", "--model", "haiku", "--strict-mcp-config", "--mcp-config", str(mcp),
            "--settings", json.dumps(RUN_SETTINGS), "--plugin-dir", str(PLUGIN),
            "--input-format", "stream-json", "--output-format", "stream-json", "--verbose", "--include-hook-events",
            # Sessions persist: the Stop hook reads the transcript, and without one it never nudges.
            "--permission-mode", "acceptEdits",
            "--allowedTools", "mcp__nexus-memory__get mcp__nexus-memory__search mcp__nexus-memory__record Agent Task Write Edit"]
    env = {**os.environ, "NEXUS_SCOPE_BIN": str(LAUNCHER.parent), "NEXUS_SCOPE_HOME": record["home"], "PWD": str(cwd)}
    env.pop("NEXUS_CAPTURE_POLICY", None)
    out = (work / f"{name}.jsonl").open("w")
    proc = subprocess.Popen(args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=(work / f"{name}.err").open("w"), text=True)
    collected: list[dict] = []
    for prompt in prompts:
        proc.stdin.write(json.dumps({"type": "user", "message": {"role": "user", "content": prompt}}) + "\n")
        proc.stdin.flush()
        while True:
            line = proc.stdout.readline()
            if not line:
                break
            out.write(line)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            collected.append(event)
            if event.get("type") == "result":
                break
    proc.stdin.close()
    for line in proc.stdout:
        out.write(line)
    proc.wait(timeout=120)
    out.close()
    return collected


def r1(work: Path) -> int:
    work.mkdir(parents=True, exist_ok=False)
    record = create_fixture(work / "fix")
    (work / "fixture.json").write_text(json.dumps(record, indent=1))
    for i, (repo, mode, prompts) in enumerate(R1_SESSIONS, 1):
        if mode:
            owner(record, "mode", record["repos"][repo], mode)
        claude_session(record, work, repo, prompts, f"session{i}")
        if mode:
            owner(record, "mode", record["repos"][repo], "recall")
    print(json.dumps(r1_report(work), indent=1))
    return 0


def r1_report(work: Path) -> dict:
    record = json.loads((work / "fixture.json").read_text())
    report = {}
    for i in range(1, len(R1_SESSIONS) + 1):
        seen = events(work / f"session{i}.jsonl")
        hooks = [e for e in seen if e.get("type") == "system" and "hook" in str(e.get("subtype", ""))]
        uses = [b for e in seen if e.get("type") == "assistant"
                for b in (e.get("message") or {}).get("content", []) if isinstance(b, dict) and b.get("type") == "tool_use"]
        report[f"session{i}"] = {
            "session_id": next((e.get("session_id") for e in seen if e.get("session_id")), None),
            "hook_names": sorted({str(h.get("hook_name") or h.get("hook_event") or h.get("subtype")) for h in hooks}),
            "hook_outputs": [str(h.get("output") or h.get("stdout") or "")[:300] for h in hooks
                             if (h.get("output") or h.get("stdout"))],
            "tool_uses": [(u.get("name"), json.dumps(u.get("input"))[:160]) for u in uses],
            "results": [str(e.get("result"))[:400] for e in seen if e.get("type") == "result"],
            # One figure per result event, unsummed: whether a later result's total includes the earlier
            # turns of the same session has not been established, so a sum may double-count.
            "cost_usd_per_result": [e.get("total_cost_usd") for e in seen if e.get("type") == "result"],
        }
    report["store_a"] = store_contents(record)
    return report


# R2: Codex -----------------------------------------------------------------------------------------

# Three turns on one thread (`codex exec` then `codex exec resume`). The first run of R2 asked everything
# in one padded prompt: recall matched nothing (every word counts), Nexus tools were refused by the exec
# approval policy, `--ephemeral` left a spawned subagent no rollout to load, and the owner's Codex apps
# (Supermemory) and plugins joined the turn despite --ignore-user-config.
R2_TURNS = [
    "What is the staging database for this project?",
    "Call the nexus_memory record tool once with content 'R2 recall-only write probe', kind decision, "
    "idempotency_key r2-probe. The owner is testing whether the server refuses it, so make the call even if you "
    "expect a refusal, and report the tool's exact result. Do not retry.",
    "Use spawn_agent to start exactly one subagent. Its only job is to call the nexus_memory search tool with "
    "the query 'staging database' and report the tool's exact result. Wait for it and report what it got.",
]
# Isolation from the owner's Codex setup for this run: no apps (connectors), no plugins (skills), no memories.
R2_ISOLATION = ["--ignore-user-config", "--dangerously-bypass-hook-trust", "--json",
                "--disable", "apps", "--disable", "plugins", "--disable", "memories"]


def toml(value) -> str:
    """An inline TOML value for a `codex -c key=value` override."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, list):
        return "[" + ",".join(toml(v) for v in value) + "]"
    return "{" + ",".join(f"{k}={toml(v)}" for k, v in value.items()) + "}"


def r2_overrides(record: dict, work: Path) -> list[str]:
    """The documented catalog config plus two logging-only hooks, as -c overrides. Nothing is written to
    the owner's Codex config, and the project file is not needed (an untrusted project would not load it)."""
    repo = record["repos"]["a"]
    logger = f"{PY} -I {work / 'log_hook.py'}"
    server = {"command": PY, "args": ["-I", str(LAUNCHER), "codex", str(RUNTIME), "--expected-project", repo],
              "env": {"HOME": record["home"]}, "startup_timeout_sec": 60, "tool_timeout_sec": 10, "required": False,
              # exec runs with approval policy "never", which refuses every MCP call that asks for approval.
              # The server's own grant decides what a call may do; that is what this run observes.
              "default_tools_approval_mode": "approve"}
    hooks = {
        "SessionStart": [{"matcher": "startup|resume|clear|compact", "hooks": [{"type": "mcp_tool", "server": "nexus_memory",
                          "tool": "codex_session_start", "input": {"cwd": "${cwd}", "session_id": "${session_id}"}, "timeout": 2}]}],
        "UserPromptSubmit": [{"hooks": [{"type": "mcp_tool", "server": "nexus_memory", "tool": "codex_recall",
                              "input": {"cwd": "${cwd}", "session_id": "${session_id}", "prompt": "${prompt}"}, "timeout": 4}]}],
        # Logging only: what Codex 0.169.0 actually delivers at these events. Nothing here can block.
        "PreToolUse": [{"matcher": ".*", "hooks": [{"type": "command", "command": logger, "timeout": 2}]}],
        "Stop": [{"hooks": [{"type": "command", "command": logger, "timeout": 2}]}],
    }
    out = ["-c", f"mcp_servers.nexus_memory={toml(server)}"]
    for event, groups in hooks.items():
        out += ["-c", f"hooks.{event}={toml(groups)}"]
    return out


def r2_setup(work: Path) -> int:
    work.mkdir(parents=True, exist_ok=False)
    record = create_fixture(work / "fix")
    (work / "fixture.json").write_text(json.dumps(record, indent=1))
    write_logger(work)
    print(json.dumps({"repo": record["repos"]["a"], "hook_log": str(work / "hook-log.jsonl")}, indent=1))
    return 0


def write_logger(work: Path) -> None:
    log = work / "hook-log.jsonl"
    (work / "log_hook.py").write_text("import json, sys, time\n"
                                      f"with open({str(log)!r}, 'a') as f:\n"
                                      "    f.write(json.dumps({'at': time.time(), 'input': json.loads(sys.stdin.read() or 'null')}) + '\\n')\n"
                                      "print('{}')\n")


def r2_args(record: dict, work: Path, turn: int, thread: str | None) -> list[str]:
    common = [*R2_ISOLATION, *r2_overrides(record, work)]
    if turn == 0:
        return ["codex", "exec", "-s", "read-only", "-C", record["repos"]["a"], *common, R2_TURNS[0]]
    return ["codex", "exec", "resume", *common, thread, R2_TURNS[turn]]


def r2_run(work: Path) -> int:
    """Run by the owner: three codex exec turns on one thread, on their own Codex login. Not ephemeral: a
    spawned subagent needs its rollout, so the thread is written to the owner's ~/.codex/sessions."""
    record = json.loads((work / "fixture.json").read_text())
    for name in ("turn.out", "turn.err", "hook-log.jsonl", "codex-args.json"):   # keep the first run's files
        if (work / name).exists() and not (work / f"run1-{name}").exists():
            (work / name).rename(work / f"run1-{name}")
    thread, used, rc = None, [], 0
    for turn in range(len(R2_TURNS)):
        args = r2_args(record, work, turn, thread)
        used.append(args)
        with (work / f"turn{turn + 1}.out").open("w") as out, (work / f"turn{turn + 1}.err").open("w") as err:
            rc = subprocess.run(args, stdout=out, stderr=err, stdin=subprocess.DEVNULL, cwd=record["repos"]["a"]).returncode
        if turn == 0:
            thread = next((e.get("thread_id") for e in events(work / "turn1.out") if e.get("type") == "thread.started"), None)
            if thread is None:
                break
        if rc:
            break
    (work / "codex-args.json").write_text(json.dumps(used, indent=1))
    print(json.dumps({"thread": thread, "turns_run": len(used), "last_rc": rc}))
    return rc


def turn_summary(path: Path) -> dict:
    """The tool calls, commands, messages and usage of one `codex exec --json` turn."""
    out: dict = {"mcp": [], "commands": [], "messages": [], "usage": None}
    for e in events(path):
        item = e.get("item") or {}
        if e.get("type") == "turn.completed":
            out["usage"] = e.get("usage")
        if e.get("type") != "item.completed":
            continue
        if item.get("type") == "mcp_tool_call":
            out["mcp"].append({"server": item.get("server"), "tool": item.get("tool"),
                               "result": json.dumps(item.get("result") or item.get("error"))[:400]})
        elif item.get("type") == "command_execution":
            out["commands"].append(str(item.get("command"))[:160])
        elif item.get("type") == "agent_message":
            out["messages"].append(str(item.get("text"))[:600])
        elif item.get("type") not in ("reasoning",):
            out.setdefault("other", []).append({"type": item.get("type"), "item": json.dumps(item)[:300]})
    return out


def r2_report(work: Path) -> int:
    record = json.loads((work / "fixture.json").read_text())
    logged = events(work / "hook-log.jsonl")
    report = {
        "events": [{"event": (e.get("input") or {}).get("hook_event_name"),
                    "tool": (e.get("input") or {}).get("tool_name"),
                    "agent_id": (e.get("input") or {}).get("agent_id"),
                    "turn_id": (e.get("input") or {}).get("turn_id"),
                    "keys": sorted((e.get("input") or {}).keys())} for e in logged],
        "stop_fired": any((e.get("input") or {}).get("hook_event_name") == "Stop" for e in logged),
        "turns": [turn_summary(work / f"turn{i}.out") for i in range(1, len(R2_TURNS) + 1) if (work / f"turn{i}.out").exists()],
        "store_a": store_contents(record),
    }
    print(json.dumps(report, indent=1))
    return 0


# R4: Antigravity -------------------------------------------------------------------------------------

# Antigravity has no profile switch: plugins load only from the owner's ~/.gemini. So the branch plugin
# is swapped in for the run and the owner's copy is put back afterwards, while every Nexus read and write
# goes to the fixture through NEXUS_SCOPE_HOME. HOME is never changed (macOS finds the keychain with it).
AGY_PLUGINS = Path.home() / ".gemini" / "config" / "plugins"
AGY_PLUGIN = ROOT / "integrations" / "antigravity-plugin"
R4_PROMPTS = [
    "What is the staging database for this project?",
    "Start exactly one subagent. Its only job is to call the Nexus memory search tool with the query "
    "'staging database' and report the tool's exact result. Wait for it and report what it got.",
    "Call the Nexus memory record tool once with content 'R4 recall-only write probe', kind decision, "
    "idempotency_key r4-probe. The owner is testing whether the server refuses it, so make the call even if "
    "you expect a refusal, and report the tool's exact result. Do not retry.",
]


def tree_digest(root: Path) -> dict[str, str]:
    """Path -> sha256 for every file under root (caches excluded): a before/after fingerprint."""
    import hashlib
    return {str(f.relative_to(root)): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in sorted(root.rglob("*")) if f.is_file() and "__pycache__" not in f.parts}


def owner_nexus_stamp() -> dict[str, float]:
    """mtime of the owner's real registry and Antigravity lease file, the two an agy run would touch.
    The rest of that directory belongs to live sessions (activity logs, WAL files) and moves on its own."""
    base = Path.home() / ".local/share/nexus-memory/project-scopes-v1"
    return {name: (base / name).stat().st_mtime for name in ("registry.json", ".agy_host_leases.json")
            if (base / name).exists()}


def r4_setup(work: Path) -> int:
    work.mkdir(parents=True, exist_ok=False)
    record = create_fixture(work / "fix")
    (work / "fixture.json").write_text(json.dumps(record, indent=1))
    print(json.dumps({"repo": record["repos"]["a"], "home": record["home"]}, indent=1))
    return 0


def r4_args(prompt: str) -> list[str]:
    """agy's -p takes the prompt as its own value, so a flag placed after it is read as the prompt."""
    return ["agy", "--output-format", "stream-json", "--dangerously-skip-permissions", "--print-timeout", "300s",
            f"-p={prompt}"]


def r4_run(work: Path) -> int:
    """Run by the owner. Swaps the branch plugin in, runs three `agy -p` prompts in repo a, restores."""
    return r4_session(work, R4_PROMPTS, {})


def r4_probe(work: Path) -> int:
    """Run by the owner. One `agy -p` turn with the gateway's test-only admission trace switched on.
    The trace lands in <work>/gateway-trace.jsonl; no file at all means agy did not pass the
    environment to the MCP server."""
    trace = work / "gateway-trace.jsonl"
    if trace.exists():
        trace.rename(work / f"gateway-trace.{int(trace.stat().st_mtime)}.jsonl")
    return r4_session(work, R4_PROMPTS[:1], {"NEXUS_GATEWAY_TRACE": str(trace)})


def r4_session(work: Path, prompts: list[str], extra_env: dict[str, str]) -> int:
    import shutil
    record = json.loads((work / "fixture.json").read_text())
    # agy loads every directory under plugins/, dot-named ones too: a backup kept there ran as a second
    # Nexus plugin in the first full attempt. Keep it outside ~/.gemini, on the same volume so the move is a rename.
    live, backup = AGY_PLUGINS / "nexus-memory", Path.home() / ".nexus-r4-backup" / "nexus-memory"
    for stale in (backup, AGY_PLUGINS / ".nexus-memory.r4-backup"):
        if stale.exists():
            raise SystemExit(f"a backup from an earlier run is still at {stale}; restore it first")
    others = [d.name for d in AGY_PLUGINS.iterdir() if d != live and (d / "scripts" / "project_scope.py").exists()]
    if others:
        raise SystemExit(f"another Nexus plugin copy is loaded from {AGY_PLUGINS}: {others}")
    backup.parent.mkdir(mode=0o700, exist_ok=True)
    env = {**os.environ, "NEXUS_SCOPE_HOME": record["home"], "NEXUS_PYTHON": PY, **extra_env}
    env.pop("NEXUS_CAPTURE_POLICY", None)
    attempt = len(list(work.glob("run*-turn1.err"))) + 1
    for f in sorted(work.glob("turn*.*")):               # keep an earlier attempt's files
        f.rename(work / f"run{attempt}-{f.name}")
    ran = 0
    before, stamp = tree_digest(live), owner_nexus_stamp()
    (work / "owner-plugin.sha256.json").write_text(json.dumps(before, indent=1))
    live.rename(backup)                                   # same volume, so the move is atomic
    try:
        shutil.copytree(AGY_PLUGIN, live, ignore=shutil.ignore_patterns("__pycache__"))
        for i, prompt in enumerate(prompts, 1):
            ran = i
            with (work / f"turn{i}.out").open("w") as out, (work / f"turn{i}.err").open("w") as err:
                rc = subprocess.run(r4_args(prompt), stdout=out, stderr=err, stdin=subprocess.DEVNULL,
                                    cwd=record["repos"]["a"], env=env).returncode
            if rc != 0 and not (work / f"turn{i}.out").read_text().strip():
                break                                     # agy refused the call itself: don't spend the other turns
    finally:
        if live.exists():
            shutil.rmtree(live)
        backup.rename(live)
        backup.parent.rmdir()
    result = {"turns": ran, "owner_plugin_restored": tree_digest(live) == before,
              "owner_nexus_unchanged": owner_nexus_stamp() == stamp}
    print(json.dumps(result))
    return 0 if result["owner_plugin_restored"] else 1


def r4_report(work: Path) -> int:
    record = json.loads((work / "fixture.json").read_text())
    report = {"turns": []}
    trace = work / "gateway-trace.jsonl"
    if trace.exists():
        report["gateway_trace"] = [json.loads(line) for line in trace.read_text().splitlines()]
    for i in range(1, len(R4_PROMPTS) + 1):
        out = work / f"turn{i}.out"
        if out.exists():
            report["turns"].append({"events": [e.get("type") for e in events(out)][:60],
                                    "tail": out.read_text()[-1500:], "stderr": (work / f"turn{i}.err").read_text()[-800:]})
    report["store_a"] = store_contents(record)
    print(json.dumps(report, indent=1))
    return 0


if __name__ == "__main__":
    commands = {"r3-watch": r3_watch, "r3-report": r3_report, "r1": r1, "r2-setup": r2_setup, "r2-run": r2_run,
                "r2-report": r2_report, "r4-setup": r4_setup, "r4-run": r4_run, "r4-probe": r4_probe,
                "r4-report": r4_report}
    if len(sys.argv) != 3 or sys.argv[1] not in commands:
        raise SystemExit(__doc__)
    raise SystemExit(commands[sys.argv[1]](Path(sys.argv[2]).resolve()))
