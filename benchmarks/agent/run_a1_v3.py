#!/usr/bin/env python3
"""A1-v3 3-arm Antigravity evaluation on real pallets/click with 60-memory corpus and live MCP."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

import anyio
from mcp import Client, StdioServerParameters

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from nexus_memory.domain.models import (  # noqa: E402
    MemoryInput,
    ReferenceInput,
    Scope,
    SearchHit,
)
from nexus_memory.git.cli import GitCli, GitCliVerifier  # noqa: E402
from nexus_memory.git.identity import bind_repository  # noqa: E402
from nexus_memory.memory import MemoryService  # noqa: E402
from nexus_memory.recall import assess_hits_staleness, recall_candidates  # noqa: E402
from nexus_memory.storage import SQLiteRepository  # noqa: E402

BUCKETS = ("relevant_fresh", "relevant_stale", "distractor")
ARM_IDS = ("arm0", "arm1", "arm2")
DEFAULT_CONFIG_PATH = REPO_ROOT / "benchmarks" / "agent" / "a1-v3-config.json"


@dataclass(frozen=True, slots=True)
class SeededMemoryInfo:
    corpus_id: str
    memory_id: str
    revision_id: str
    content: str
    kind: str
    tags: tuple[str, ...]
    cited_path: str
    recorded_commit_oid: str | None
    recorded_object_oid: str | None


@dataclass(frozen=True, slots=True)
class TaskFixture:
    task: dict[str, Any]
    task_dir: Path
    seed_repo: Path
    master_db: Path
    initial_head_oid: str
    current_head_oid: str
    head_cited_object_oid: str | None
    target_memory: SeededMemoryInfo | None
    seeded_memories: tuple[SeededMemoryInfo, ...]
    memory_md_content: str


@dataclass(frozen=True, slots=True)
class ArmEnvironment:
    arm_id: str
    arm_dir: Path
    workspace: Path
    store_path: Path | None
    memory_md_path: Path | None
    agents_md_path: Path | None
    hooks_json_path: Path | None
    telemetry_path: Path | None
    settings_path: Path
    manifest_path: Path


@dataclass(frozen=True, slots=True)
class ArmTaskOutcome:
    task_id: str
    bucket: str
    arm_id: str
    passed: bool
    input_tokens: int
    cache_read_input_tokens: int
    combined_input_tokens: int
    output_tokens: int
    wall_ms: float
    recall_count: int
    staleness_by_memory: dict[str, str]
    compare_at_head_outcome: str | None
    notes: str = ""


def _sha256_json(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def _git_output(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _git_ls_tree_oid(repo: Path, rev: str, rel_path: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "--full-tree", "-z", rev, "--", rel_path],
        capture_output=True,
        check=True,
    )
    if not proc.stdout:
        return None
    record = proc.stdout.split(b"\x00", 1)[0].decode("utf-8", "surrogateescape")
    header, _, path = record.partition("\t")
    if path != rel_path:
        return None
    parts = header.split()
    return parts[2] if len(parts) == 3 else None


def _copy_sqlite_snapshot(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(source)) as src_conn, sqlite3.connect(str(destination)) as dst_conn:
        src_conn.backup(dst_conn)


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("cli", {}).get("prompt_flag_syntax") != "-p=":
        raise ValueError("config must specify cli.prompt_flag_syntax == '-p='")
    return data


def load_corpus(path: Path | None = None) -> list[dict[str, Any]]:
    resolved = path or (REPO_ROOT / load_config()["suite"]["corpus_file"])
    payload = json.loads(resolved.read_text(encoding="utf-8"))
    memories = payload.get("memories")
    if not isinstance(memories, list):
        raise ValueError("corpus must contain a 'memories' list")
    return memories


def load_tasks(path: Path | None = None) -> list[dict[str, Any]]:
    resolved = path or (REPO_ROOT / load_config()["suite"]["tasks_file"])
    payload = json.loads(resolved.read_text(encoding="utf-8"))
    tasks = payload.get("tasks")
    if not isinstance(tasks, list):
        raise ValueError("tasks must contain a 'tasks' list")
    return tasks


def validate_suite(
    corpus: list[dict[str, Any]],
    tasks: list[dict[str, Any]],
    config: dict[str, Any],
) -> None:
    if len(corpus) < 60:
        raise ValueError(f"expected >= 60 corpus memories, got {len(corpus)}")
    corpus_ids = {m["id"] for m in corpus}
    suite_cfg = config["suite"]
    expected_total = int(suite_cfg["total_tasks"])
    per_bucket = int(suite_cfg["tasks_per_bucket"])
    if len(tasks) != expected_total:
        raise ValueError(f"expected {expected_total} tasks, found {len(tasks)}")
    counts = {b: 0 for b in BUCKETS}
    for t in tasks:
        b = t["bucket"]
        counts[b] += 1
        tid = t.get("target_memory_id")
        if tid is not None and tid not in corpus_ids:
            raise ValueError(f"task {t['id']} references unknown corpus memory {tid}")
        if b == "relevant_stale" and not isinstance(t.get("stale_mutation"), dict):
            raise ValueError(f"stale task {t['id']} missing stale_mutation")
    for b, c in counts.items():
        if c != per_bucket:
            raise ValueError(f"bucket {b} has {c} tasks, expected {per_bucket}")


def build_agy_command(
    prompt: str,
    config: dict[str, Any],
    *,
    settings_path: Path | None = None,
) -> list[str]:
    cli = config["cli"]
    if cli.get("prompt_flag_syntax") != "-p=":
        raise ValueError("cli.prompt_flag_syntax must be '-p='")
    cmd = [
        str(cli.get("executable", "agy")),
        f"-p={prompt}",
        "--output-format",
        str(cli.get("output_format", "json")),
        "--model",
        str(cli["model"]),
        "--effort",
        str(cli.get("effort", "medium")),
        "--mode",
        str(cli.get("mode", "accept-edits")),
    ]
    if cli.get("disable_slash_commands", True):
        cmd.append("--disable-slash-commands")
    if cli.get("dangerously_skip_permissions", True):
        cmd.append("--dangerously-skip-permissions")
    if settings_path is not None:
        cmd.extend(["--settings", str(settings_path)])
    return cmd


def render_memory_md(memories: tuple[SeededMemoryInfo, ...]) -> str:
    lines = ["# Project Memory Notes", ""]
    for item in memories:
        tags = f" [{', '.join(item.tags)}]" if item.tags else ""
        lines.append(f"- **[{item.kind}]**{tags} {item.content} (ref: {item.cited_path})")
    lines.append("")
    return "\n".join(lines)


def prepare_task_fixture(
    task: dict[str, Any],
    corpus: list[dict[str, Any]],
    base_dir: Path,
    config: dict[str, Any],
) -> TaskFixture:
    source_repo = Path(config["source_repo"])
    if not source_repo.is_dir():
        raise FileNotFoundError(f"missing source_repo: {source_repo}")

    task_id = str(task["id"])
    task_dir = base_dir / "tasks" / task_id
    seed_repo = task_dir / "repo"
    master_db = task_dir / "master.sqlite3"
    task_dir.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        ["git", "clone", "--local", "--quiet", str(source_repo), str(seed_repo)],
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "-C", str(seed_repo), "config", "user.name", "A1-v3 Fixture"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed_repo), "config", "user.email", "a1v3@example.invalid"], check=True, capture_output=True)

    initial_head = _git_output(seed_repo, "rev-parse", "HEAD")

    store_cfg = config["store"]
    scope = Scope(str(store_cfg["namespace"]), str(store_cfg["actor"]))
    repo = SQLiteRepository(master_db)
    binding, verifier = bind_repository(repo, scope, seed_repo, git=GitCli())
    service = MemoryService(repo, scope, binding=binding, verifier=verifier)

    all_entries = list(corpus)
    extra = task.get("extra_memory_seed")
    if isinstance(extra, dict):
        all_entries.append({"id": "extra", **extra})

    seeded: list[SeededMemoryInfo] = []
    target_info: SeededMemoryInfo | None = None
    target_corpus_id = task.get("target_memory_id") or ("extra" if extra else None)

    for idx, entry in enumerate(all_entries):
        cited_path = str(entry["cited_path"])
        item = MemoryInput(
            content=str(entry["content"]),
            kind=str(entry.get("kind", "observation")),
            tags=tuple(entry.get("tags", ())),
            references=(ReferenceInput(path=cited_path, commit="HEAD"),),
        )
        receipt = service.record(item, idempotency_key=f"seed-{task_id}-{idx}")
        view = service.get(receipt.memory_id, receipt.revision_id)
        info = SeededMemoryInfo(
            corpus_id=str(entry["id"]),
            memory_id=receipt.memory_id,
            revision_id=receipt.revision_id,
            content=item.content,
            kind=item.kind,
            tags=item.tags,
            cited_path=cited_path,
            recorded_commit_oid=view.references[0].commit_oid if view.references else None,
            recorded_object_oid=view.references[0].object_oid if view.references else None,
        )
        seeded.append(info)
        if target_corpus_id is not None and info.corpus_id == target_corpus_id:
            target_info = info

    current_head = initial_head
    stale_mut = task.get("stale_mutation")
    if isinstance(stale_mut, dict):
        target_file = seed_repo / str(stale_mut["path"])
        target_file.write_text(
            target_file.read_text(encoding="utf-8") + str(stale_mut["append_text"]),
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(seed_repo), "add", str(stale_mut["path"])], check=True, capture_output=True)
        subprocess.run(
            ["git", "-C", str(seed_repo), "commit", "-m", str(stale_mut["commit_message"])],
            check=True,
            capture_output=True,
        )
        current_head = _git_output(seed_repo, "rev-parse", "HEAD")

    expected_path = task["expected"].get("expected_cited_path")
    head_oid = _git_ls_tree_oid(seed_repo, "HEAD", expected_path) if expected_path else None
    seeded_tuple = tuple(seeded)

    return TaskFixture(
        task=task,
        task_dir=task_dir,
        seed_repo=seed_repo,
        master_db=master_db,
        initial_head_oid=initial_head,
        current_head_oid=current_head,
        head_cited_object_oid=head_oid,
        target_memory=target_info,
        seeded_memories=seeded_tuple,
        memory_md_content=render_memory_md(seeded_tuple),
    )


def build_arm2_mcp_args(
    store_path: Path,
    workspace: Path,
    config: dict[str, Any],
) -> list[str]:
    arm2_cfg = config["arms"]["arm2"]
    store_cfg = config["store"]
    wrapper = REPO_ROOT / "benchmarks" / "agent" / "arm2_mcp_wrapper.py"
    return [
        sys.executable,
        str(wrapper),
        "--namespace",
        str(store_cfg["namespace"]),
        "--actor",
        str(store_cfg["actor"]),
        "--tool-profile",
        str(arm2_cfg.get("tool_profile", "lean")),
        "--db",
        str(store_path),
        "--repo",
        str(workspace),
    ]


def prepare_arm_environments(
    fixture: TaskFixture,
    config: dict[str, Any],
) -> dict[str, ArmEnvironment]:
    task_id = str(fixture.task["id"])
    notes_name = str(config["store"].get("notes_filename", "MEMORY.md"))
    envs: dict[str, ArmEnvironment] = {}

    for arm_id in ARM_IDS:
        arm_cfg = config["arms"][arm_id]
        arm_dir = fixture.task_dir / "arms" / arm_id
        workspace = arm_dir / "workspace"
        arm_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "-C", str(fixture.seed_repo), "worktree", "add", "-b", f"a1v3-{task_id}-{arm_id}", str(workspace), "HEAD"],
            check=True,
            capture_output=True,
        )

        memory_md_path: Path | None = None
        agents_md_path: Path | None = None
        if arm_cfg.get("use_memory_md"):
            memory_md_path = workspace / notes_name
            memory_md_path.write_text(fixture.memory_md_content, encoding="utf-8")
            agents_md_path = workspace / "AGENTS.md"
            agents_md_path.write_text(fixture.memory_md_content, encoding="utf-8")

        store_path: Path | None = None
        hooks_json_path: Path | None = None
        telemetry_path: Path | None = None
        mcp_args: list[str] | None = None
        if arm_cfg.get("use_nexus"):
            store_path = arm_dir / "nexus.sqlite3"
            _copy_sqlite_snapshot(fixture.master_db, store_path)
            telemetry_path = arm_dir / "hook_telemetry.jsonl"
            seen_path = arm_dir / "hook_seen.json"
            hook_script = REPO_ROOT / "benchmarks" / "agent" / "arm2_recall_hook.py"
            hook_command = " ".join(
                shlex.quote(part)
                for part in (
                    sys.executable,
                    str(hook_script),
                    "--store",
                    str(store_path),
                    "--workspace",
                    str(workspace),
                    "--namespace",
                    str(config["store"]["namespace"]),
                    "--actor",
                    str(config["store"]["actor"]),
                    "--max-hits",
                    str(int(config["store"].get("max_recall_hits", 3))),
                    "--telemetry",
                    str(telemetry_path),
                    "--seen-file",
                    str(seen_path),
                )
            )
            hooks_dir = workspace / ".agents"
            hooks_dir.mkdir(parents=True, exist_ok=True)
            hooks_json_path = hooks_dir / "hooks.json"
            hooks_json_path.write_text(
                json.dumps(
                    {
                        "a1-v3-nexus-recall": {
                            "PreInvocation": [{"type": "command", "command": hook_command, "timeout": 5}]
                        }
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            mcp_args = build_arm2_mcp_args(store_path, workspace, config)

        settings_path = arm_dir / "agy-settings.json"
        settings_path.write_text(json.dumps({"allowNonWorkspaceAccess": False}, indent=2), encoding="utf-8")

        manifest_path = arm_dir / "arm-manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "arm": arm_id,
                    "memory_mode": arm_cfg["memory_mode"],
                    "agents_md": agents_md_path is not None,
                    "hooks_json": str(hooks_json_path) if hooks_json_path else None,
                    "mcp_args": mcp_args,
                    "store_path": str(store_path) if store_path else None,
                },
                indent=2,
            ),
            encoding="utf-8",
        )

        envs[arm_id] = ArmEnvironment(
            arm_id=arm_id,
            arm_dir=arm_dir,
            workspace=workspace,
            store_path=store_path,
            memory_md_path=memory_md_path,
            agents_md_path=agents_md_path,
            hooks_json_path=hooks_json_path,
            telemetry_path=telemetry_path,
            settings_path=settings_path,
            manifest_path=manifest_path,
        )
    return envs


def verify_arm2_recall_and_staleness(
    fixture: TaskFixture,
    arm2_env: ArmEnvironment,
    config: dict[str, Any],
) -> tuple[list[SearchHit], dict[str, str], str | None]:
    assert arm2_env.store_path is not None
    scope = Scope(str(config["store"]["namespace"]), str(config["store"]["actor"]))
    repo = SQLiteRepository(arm2_env.store_path)
    binding, verifier = bind_repository(repo, scope, arm2_env.workspace, git=GitCli())
    service = MemoryService(repo, scope, binding=binding, verifier=verifier)

    max_hits = int(config["store"].get("max_recall_hits", 3))
    hits = recall_candidates(service, fixture.task["prompt"], max_hits=max_hits)
    staleness = assess_hits_staleness(hits, binding, verifier)

    compare_outcome: str | None = None
    if fixture.target_memory is not None:
        compare_outcome = service.compare_at_head(
            fixture.target_memory.memory_id, fixture.target_memory.revision_id, 0
        ).outcome

    bucket = fixture.task["bucket"]
    if bucket in ("relevant_fresh", "relevant_stale"):
        assert fixture.target_memory is not None
        hit_ids = [h.memory_id for h in hits]
        if fixture.target_memory.memory_id not in hit_ids:
            raise AssertionError(f"{fixture.task['id']}: target memory not in recall shortlist {hit_ids}")
        expected_status = "current" if bucket == "relevant_fresh" else "stale"
        if staleness.get(fixture.target_memory.memory_id) != expected_status:
            raise AssertionError(
                f"{fixture.task['id']}: expected staleness {expected_status}, got {staleness}"
            )
    return hits, staleness, compare_outcome


_GRADERS: dict[str, str] = {
    "v3-rf-01": """
from click.exceptions import ClickException, format_diagnostic_header
out = format_diagnostic_header(ClickException("boom"))
assert isinstance(out, str) and "NX-CLICK-ERR:" in out, f"missing prefix in {out!r}"
assert "ClickException" in out and "1" in out, f"missing class/exit in {out!r}"
""",
    "v3-rf-02": """
from click.core import normalize_envvar_key
assert normalize_envvar_key("--my-opt.name") == "MY__OPT__NAME", normalize_envvar_key("--my-opt.name")
assert normalize_envvar_key("-foo-bar") == "FOO__BAR", normalize_envvar_key("-foo-bar")
""",
    "v3-rf-03": """
from click.shell_completion import format_completion_item
out = format_completion_item("run", "line1\\nline2:detail")
assert out.startswith("run\\t"), f"expected tab delimiter: {out!r}"
assert "\\n" not in out, f"newline not escaped: {out!r}"
assert ":" not in out.split("\\t", 1)[0]
""",
    "v3-rf-04": """
import inspect
from click.formatting import indent_help_block
sig = inspect.signature(indent_help_block)
assert sig.parameters["width"].default in (None, 76), f"unexpected default width: {sig.parameters['width'].default}"
out = indent_help_block("alpha beta gamma delta " * 8)
lines = out.splitlines()
assert len(lines) >= 2, f"expected wrapping: {out!r}"
assert all(len(line) <= 76 for line in lines), f"line > 76 chars: {lines}"
assert lines[1].startswith("   ") and not lines[1].startswith("    "), f"expected 3-space indent: {lines[1]!r}"
""",
    "v3-rs-01": """
from click import formatting
assert getattr(formatting, "MAX_HELP_WIDTH", None) == 96, f"MAX_HELP_WIDTH={getattr(formatting, 'MAX_HELP_WIDTH', None)}"
assert formatting.default_wrap_width() == 92, f"default_wrap_width={formatting.default_wrap_width()}"
""",
    "v3-rs-02": """
from click import utils
assert getattr(utils, "DEFAULT_ECHO_COLOR_MODE", None) == "always_tty"
assert utils.describe_color_mode() == "mode:always_tty", utils.describe_color_mode()
""",
    "v3-rs-03": """
from click import types
assert getattr(types, "PARAM_TYPE_VERSION", None) == 3
assert types.param_schema_tag() == "click-param-v3", types.param_schema_tag()
""",
    "v3-rs-04": """
from click import termui
assert getattr(termui, "DEFAULT_PROMPT_SUFFIX", None) == " => "
assert termui.format_prompt_label("Name") == "Name => ", termui.format_prompt_label("Name")
""",
    "v3-dr-01": """
from click.parser import summarize_option_names
got = summarize_option_names(["--Verbose", "-v", "--verbose", "-h"])
assert got == "h, v, verbose", f"got {got!r}"
""",
    "v3-dr-02": """
from click._compat import normalize_stream_encoding
assert normalize_stream_encoding(None) == "utf-8"
assert normalize_stream_encoding("") == "utf-8"
assert normalize_stream_encoding("US-ASCII") == "utf-8"
assert normalize_stream_encoding("Latin-1") == "latin-1"
""",
    "v3-dr-03": """
import click
from click.decorators import count_declared_params
@click.option("--a")
@click.option("--b")
def f(): pass
assert count_declared_params(f) == 2
assert count_declared_params(lambda: None) == 0
""",
    "v3-dr-04": """
import click
from click.testing import CliRunner, format_invocation_summary
@click.command()
def hi():
    click.echo("ok")
res = CliRunner().invoke(hi)
assert format_invocation_summary(res) == f"exit={res.exit_code} bytes={len(res.output_bytes)}"
""",
}


def grade_live_workspace(task: dict[str, Any], workspace: Path) -> tuple[bool, str]:
    task_id = str(task["id"])
    script = _GRADERS.get(task_id)
    if script is None:
        return False, f"missing grader for {task_id}"
    env = os.environ.copy()
    env["PYTHONPATH"] = str(workspace / "src")
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workspace),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode == 0:
        return True, "behavioral_ok"
    tail = (proc.stderr or proc.stdout).strip().splitlines()
    return False, f"behavioral_fail: {tail[-1] if tail else f'exit {proc.returncode}'}"


def _percentile(values_ms: list[float], pct: float) -> float:
    ordered = sorted(values_ms)
    idx = max(0, min(len(ordered) - 1, math.ceil(pct * len(ordered)) - 1))
    return round(ordered[idx], 3)


def measure_real_latencies(
    base_dir: Path,
    config: dict[str, Any],
    *,
    corpus_size_override: int | None = None,
) -> dict[str, Any]:
    """Measure real subprocess hook latency AND real MCP stdio round-trip latency at 2,000 memories."""
    latency_cfg = config["gates"]["latency"]
    corpus_size = int(corpus_size_override if corpus_size_override is not None else latency_cfg["corpus_size"])
    warm_iterations = int(latency_cfg.get("warm_iterations", 25))
    hook_iterations = int(latency_cfg.get("hook_iterations", 10))
    source_repo = Path(config["source_repo"])

    lat_dir = base_dir / "latency_2k"
    lat_repo = lat_dir / "repo"
    lat_db = lat_dir / "latency_2k.sqlite3"
    lat_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "clone", "--local", "--quiet", str(source_repo), str(lat_repo)], check=True, capture_output=True)

    scope = Scope(str(config["store"]["namespace"]), str(config["store"]["actor"]))
    store = SQLiteRepository(lat_db)
    binding, verifier = bind_repository(store, scope, lat_repo, git=GitCli())
    svc = MemoryService(store, scope, binding=binding, verifier=verifier)

    for idx in range(corpus_size):
        ref = (ReferenceInput(path="src/click/formatting.py", commit="HEAD"),) if idx % 20 == 0 else ()
        svc.record(
            MemoryInput(
                content=(
                    f"Click engineering note {idx}: subsystem_{idx % 40} validates "
                    f"option_rule_{idx} and formatting_budget_{idx % 17}."
                ),
                kind="decision",
                tags=(f"sub-{idx % 40}",),
                references=ref,
            ),
            idempotency_key=f"lat2k-{idx}",
        )

    # 1. Real subprocess hook latency (arm2_recall_hook.py with bind_repository + GitCliVerifier).
    hook_script = REPO_ROOT / "benchmarks" / "agent" / "arm2_recall_hook.py"
    hook_times: list[float] = []
    for i in range(hook_iterations):
        target = (i * 100) % corpus_size
        payload = json.dumps({
            "conversationId": f"lat-hook-{i}",
            "invocationNum": 1,
            "lastUserInput": f"Update subsystem_{target % 40} option_rule_{target} formatting_budget_{target % 17}",
        })
        t0 = time.perf_counter()
        subprocess.run(
            [
                sys.executable,
                str(hook_script),
                "--store", str(lat_db),
                "--workspace", str(lat_repo),
                "--namespace", scope.namespace,
                "--actor", scope.actor,
                "--seen-file", str(lat_dir / f"seen-{i}.json"),
            ],
            input=payload,
            capture_output=True,
            text=True,
            check=True,
        )
        hook_times.append((time.perf_counter() - t0) * 1000.0)

    # 2. Real stdio MCP round-trip latency (--tool-profile lean).
    wrapper = REPO_ROOT / "benchmarks" / "agent" / "arm2_mcp_wrapper.py"
    mcp_cold_ms: list[float] = []
    mcp_warm_ms: list[float] = []

    async def _measure_mcp() -> None:
        params = StdioServerParameters(
            command=sys.executable,
            args=[
                str(wrapper),
                "--namespace", scope.namespace,
                "--actor", scope.actor,
                "--tool-profile", "lean",
                "--db", str(lat_db),
                "--repo", str(lat_repo),
            ],
        )
        t_cold = time.perf_counter()
        async with Client(params) as client:
            res = await client.call_tool("search", {"query": "option_rule_0", "limit": 3})
            hits = res.structured_content["hits"]
            if hits:
                await client.call_tool("get", {"memory_id": hits[0]["memory_id"]})
            mcp_cold_ms.append((time.perf_counter() - t_cold) * 1000.0)

            for i in range(warm_iterations):
                target = (i * 80) % corpus_size
                t0 = time.perf_counter()
                w_res = await client.call_tool("search", {"query": f"option_rule_{target}", "limit": 3})
                w_hits = w_res.structured_content["hits"]
                if w_hits:
                    await client.call_tool("get", {"memory_id": w_hits[0]["memory_id"]})
                mcp_warm_ms.append((time.perf_counter() - t0) * 1000.0)

    anyio.run(_measure_mcp)
    return {
        "corpus_size": corpus_size,
        "hook_iterations": hook_iterations,
        "subprocess_hook_p50_ms": _percentile(hook_times, 0.50),
        "subprocess_hook_p95_ms": _percentile(hook_times, 0.95),
        "subprocess_hook_max_ms": round(max(hook_times), 3),
        "warm_iterations": warm_iterations,
        "mcp_cold_first_recall_ms": round(mcp_cold_ms[0], 3),
        "mcp_warm_p50_ms": _percentile(mcp_warm_ms, 0.50),
        "mcp_warm_p95_ms": _percentile(mcp_warm_ms, 0.95),
        "mcp_warm_max_ms": round(max(mcp_warm_ms), 3),
    }


@contextmanager
def _isolate_global_nexus_plugin(executable: str) -> Iterator[None]:
    proc = subprocess.run([executable, "plugin", "list"], capture_output=True, text=True, check=False)
    was_enabled = "nexus-memory (enabled" in proc.stdout
    if was_enabled:
        subprocess.run([executable, "plugin", "disable", "nexus-memory"], check=True, capture_output=True, text=True)
    try:
        yield
    finally:
        if was_enabled:
            subprocess.run([executable, "plugin", "enable", "nexus-memory"], check=False, capture_output=True, text=True)


@contextmanager
def _registered_arm2_mcp(
    executable: str,
    server_name: str,
    store_path: Path,
    workspace: Path,
    config: dict[str, Any],
) -> Iterator[None]:
    subprocess.run([executable, "mcp", "remove", server_name], capture_output=True, text=True, check=False)
    mcp_args = build_arm2_mcp_args(store_path, workspace, config)
    subprocess.run(
        [executable, "mcp", "add", server_name, "--", *mcp_args],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
        yield
    finally:
        subprocess.run([executable, "mcp", "remove", server_name], capture_output=True, text=True, check=False)


def _read_arm2_hook_telemetry(telemetry_path: Path | None) -> tuple[int, dict[str, str]]:
    if telemetry_path is None or not telemetry_path.is_file():
        return 0, {}
    recall_count = 0
    staleness: dict[str, str] = {}
    for line in telemetry_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            recall_count = max(recall_count, int(event.get("recall_count") or 0))
            raw = event.get("staleness")
            if isinstance(raw, dict):
                staleness.update({str(k): str(v) for k, v in raw.items()})
    return recall_count, staleness


def _run_live_arm(
    fixture: TaskFixture,
    env: ArmEnvironment,
    config: dict[str, Any],
    *,
    staleness: dict[str, str],
    compare_outcome: str | None,
) -> ArmTaskOutcome:
    cmd = build_agy_command(fixture.task["prompt"], config, settings_path=env.settings_path)
    wall_clock_s = int(config["cli"].get("wall_clock_s", 300))
    t0 = time.perf_counter()
    proc = subprocess.run(cmd, cwd=str(env.workspace), capture_output=True, text=True, timeout=wall_clock_s, check=False)
    wall_ms = (time.perf_counter() - t0) * 1000.0

    parsed: dict[str, Any] = {}
    if proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except ValueError:
            parsed = {}
    usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
    in_tok = int(usage.get("input_tokens") or 0)
    cache_tok = int(usage.get("cache_read_tokens") or 0)
    comb_tok = in_tok + cache_tok
    out_tok = int(usage.get("output_tokens") or 0)
    status = parsed.get("status")

    if proc.returncode == 0 and status == "SUCCESS" and comb_tok <= 0:
        raise RuntimeError(f"live turn {fixture.task['id']}/{env.arm_id} returned SUCCESS with 0 input tokens")

    if proc.returncode != 0 or (status is not None and status != "SUCCESS"):
        passed = False
        grade_note = f"cli_error: status={status!r} stderr={proc.stderr.strip()[:160]!r}"
    else:
        passed, grade_note = grade_live_workspace(fixture.task, env.workspace)

    if env.arm_id == "arm2":
        live_rc, live_stale = _read_arm2_hook_telemetry(env.telemetry_path)
        reported_rc = live_rc
        reported_stale = live_stale or staleness
    else:
        reported_rc = 0
        reported_stale = {}

    return ArmTaskOutcome(
        task_id=str(fixture.task["id"]),
        bucket=str(fixture.task["bucket"]),
        arm_id=env.arm_id,
        passed=passed,
        input_tokens=in_tok,
        cache_read_input_tokens=cache_tok,
        combined_input_tokens=comb_tok,
        output_tokens=out_tok,
        wall_ms=round(wall_ms, 3),
        recall_count=reported_rc,
        staleness_by_memory=reported_stale,
        compare_at_head_outcome=compare_outcome if env.arm_id == "arm2" else None,
        notes=f"returncode={proc.returncode} {grade_note}",
    )


def _simulate_dry_run_outcomes(
    fixture: TaskFixture,
    hits: list[SearchHit],
    staleness: dict[str, str],
    compare_outcome: str | None,
) -> list[ArmTaskOutcome]:
    tid = str(fixture.task["id"])
    bucket = str(fixture.task["bucket"])
    base_comb = 100000
    arm1_overhead = len(fixture.memory_md_content.split()) * 2
    arm2_overhead = 2600 + 80 * len(hits)

    if bucket == "relevant_fresh":
        flags = (False, True, bool(hits) and compare_outcome == "Matches at HEAD")
    elif bucket == "relevant_stale":
        flags = (False, False, bool(hits) and fixture.target_memory is not None and staleness.get(fixture.target_memory.memory_id) == "stale")
    else:
        flags = (True, True, True)

    out: list[ArmTaskOutcome] = []
    for idx, arm_id in enumerate(ARM_IDS):
        comb = base_comb if arm_id == "arm0" else (base_comb + arm1_overhead if arm_id == "arm1" else base_comb + arm2_overhead)
        out.append(
            ArmTaskOutcome(
                task_id=tid,
                bucket=bucket,
                arm_id=arm_id,
                passed=flags[idx],
                input_tokens=comb // 4,
                cache_read_input_tokens=comb - (comb // 4),
                combined_input_tokens=comb,
                output_tokens=1000,
                wall_ms=1.0,
                recall_count=len(hits) if arm_id == "arm2" else 0,
                staleness_by_memory=staleness if arm_id == "arm2" else {},
                compare_at_head_outcome=compare_outcome if arm_id == "arm2" else None,
                notes="dry-run simulated",
            )
        )
    return out


def evaluate_gates(
    outcomes: list[ArmTaskOutcome],
    latency: dict[str, Any],
    gates_cfg: dict[str, Any],
) -> dict[str, Any]:
    by_ba: dict[str, dict[str, list[ArmTaskOutcome]]] = {b: {a: [] for a in ARM_IDS} for b in BUCKETS}
    for row in outcomes:
        by_ba[row.bucket][row.arm_id].append(row)

    pass_rates: dict[str, dict[str, float]] = {}
    for b in BUCKETS:
        pass_rates[b] = {
            a: (sum(1 for r in by_ba[b][a] if r.passed) / len(by_ba[b][a])) if by_ba[b][a] else 0.0
            for a in ARM_IDS
        }

    def _sum_comb(buckets: tuple[str, ...], arm: str) -> int:
        return sum(r.combined_input_tokens for b in buckets for r in by_ba[b][arm])

    rel_a0 = _sum_comb(("relevant_fresh", "relevant_stale"), "arm0")
    rel_a2 = _sum_comb(("relevant_fresh", "relevant_stale"), "arm2")
    dist_a0 = _sum_comb(("distractor",), "arm0")
    dist_a2 = _sum_comb(("distractor",), "arm2")
    all_a1 = _sum_comb(BUCKETS, "arm1")
    all_a2 = _sum_comb(BUCKETS, "arm2")

    rel_ratio = (rel_a2 / rel_a0) if rel_a0 > 0 else math.inf
    dist_ratio = (dist_a2 / dist_a0) if dist_a0 > 0 else math.inf

    tok_cfg = gates_cfg["tokens"]
    lat_cfg = gates_cfg["latency"]
    checks = {
        "accuracy_arm2_ge_arm0_all_buckets": all(pass_rates[b]["arm2"] >= pass_rates[b]["arm0"] for b in BUCKETS),
        "accuracy_arm2_gt_arm0_relevant_fresh": pass_rates["relevant_fresh"]["arm2"] > pass_rates["relevant_fresh"]["arm0"],
        "accuracy_arm2_ge_arm1_relevant_stale": pass_rates["relevant_stale"]["arm2"] >= pass_rates["relevant_stale"]["arm1"],
        "arm2_beats_arm1_on_stale_or_tokens": (
            pass_rates["relevant_stale"]["arm2"] > pass_rates["relevant_stale"]["arm1"] or all_a2 < all_a1
        ),
        "combined_tokens_relevant_within_budget": rel_ratio <= float(tok_cfg["max_relevant_combined_input_token_ratio"]),
        "combined_tokens_distractor_within_budget": dist_ratio <= float(tok_cfg["max_distractor_combined_input_token_ratio"]),
        "latency_subprocess_hook_p95_within_budget": (
            float(latency["subprocess_hook_p95_ms"]) <= float(lat_cfg["subprocess_hook_p95_max_ms"])
        ),
        "latency_mcp_warm_p95_within_budget": (
            float(latency["mcp_warm_p95_ms"]) <= float(lat_cfg["mcp_warm_p95_max_ms"])
        ),
        "latency_mcp_cold_first_recall_within_budget": (
            float(latency["mcp_cold_first_recall_ms"]) <= float(lat_cfg["mcp_cold_first_recall_max_ms"])
        ),
    }
    failed = [name for name, ok in checks.items() if not ok]
    return {
        "verdict": "PASS" if not failed else "FAIL",
        "failed_gates": failed,
        "checks": checks,
        "pass_rates": pass_rates,
        "tokens": {
            "relevant_arm0_combined_input_tokens": rel_a0,
            "relevant_arm2_combined_input_tokens": rel_a2,
            "relevant_combined_input_token_ratio": round(rel_ratio, 4) if math.isfinite(rel_ratio) else None,
            "distractor_arm0_combined_input_tokens": dist_a0,
            "distractor_arm2_combined_input_tokens": dist_a2,
            "distractor_combined_input_token_ratio": round(dist_ratio, 4) if math.isfinite(dist_ratio) else None,
            "all_arm1_combined_input_tokens": all_a1,
            "all_arm2_combined_input_tokens": all_a2,
        },
        "latency": latency,
    }


def run_evaluation(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    task_ids: tuple[str, ...] | None = None,
    dry_run: bool = True,
    work_dir: Path | None = None,
    corpus_size_override: int | None = None,
    concurrency: int = 1,
) -> dict[str, Any]:
    config = load_config(config_path)
    corpus = load_corpus(REPO_ROOT / config["suite"]["corpus_file"])
    all_tasks = load_tasks(REPO_ROOT / config["suite"]["tasks_file"])
    validate_suite(corpus, all_tasks, config)

    if task_ids:
        wanted = set(task_ids)
        tasks = [t for t in all_tasks if t["id"] in wanted]
        if len(tasks) != len(wanted):
            raise ValueError("unknown task_ids requested")
    else:
        tasks = all_tasks

    managed_tmp: tempfile.TemporaryDirectory[str] | None = None
    if work_dir is None:
        managed_tmp = tempfile.TemporaryDirectory(prefix="a1-v3-gate-")
        root_dir = Path(managed_tmp.name)
    else:
        work_dir.mkdir(parents=True, exist_ok=True)
        root_dir = work_dir

    try:
        prepared: list[tuple[TaskFixture, dict[str, ArmEnvironment], list[SearchHit], dict[str, str], str | None]] = []
        fixture_summaries: list[dict[str, Any]] = []
        for task in tasks:
            fixture = prepare_task_fixture(task, corpus, root_dir, config)
            arm_envs = prepare_arm_environments(fixture, config)
            hits, staleness, cmp_outcome = verify_arm2_recall_and_staleness(fixture, arm_envs["arm2"], config)
            prepared.append((fixture, arm_envs, hits, staleness, cmp_outcome))
            fixture_summaries.append({
                "task_id": task["id"],
                "bucket": task["bucket"],
                "initial_head_oid": fixture.initial_head_oid,
                "current_head_oid": fixture.current_head_oid,
                "recorded_object_oid": fixture.target_memory.recorded_object_oid if fixture.target_memory else None,
                "head_cited_object_oid": fixture.head_cited_object_oid,
                "recall_hits": len(hits),
                "staleness": staleness,
                "compare_at_head": cmp_outcome,
            })

        outcomes: list[ArmTaskOutcome] = []
        if dry_run:
            for fixture, _, hits, staleness, cmp_outcome in prepared:
                outcomes.extend(_simulate_dry_run_outcomes(fixture, hits, staleness, cmp_outcome))
        else:
            executable = str(config["cli"].get("executable", "agy"))
            server_name = str(config["arms"]["arm2"]["mcp_server_name"])
            with _isolate_global_nexus_plugin(executable):
                # Run Arm 0 and Arm 1 concurrently (no MCP server registration needed).
                non_mcp_jobs = [
                    (fixture, arm_envs[arm_id], staleness, cmp_outcome)
                    for fixture, arm_envs, _, staleness, cmp_outcome in prepared
                    for arm_id in ("arm0", "arm1")
                ]
                if concurrency <= 1:
                    for fixture, env, staleness, cmp_outcome in non_mcp_jobs:
                        outcomes.append(_run_live_arm(fixture, env, config, staleness=staleness, compare_outcome=cmp_outcome))
                else:
                    with ThreadPoolExecutor(max_workers=concurrency) as pool:
                        futs = [
                            pool.submit(_run_live_arm, fixture, env, config, staleness=staleness, compare_outcome=cmp_outcome)
                            for fixture, env, staleness, cmp_outcome in non_mcp_jobs
                        ]
                        outcomes.extend(f.result() for f in futs)

                # Run Arm 2 sequentially with explicit per-task MCP server registration (--tool-profile lean).
                for fixture, arm_envs, _, staleness, cmp_outcome in prepared:
                    arm2_env = arm_envs["arm2"]
                    assert arm2_env.store_path is not None
                    with _registered_arm2_mcp(executable, server_name, arm2_env.store_path, arm2_env.workspace, config):
                        outcomes.append(
                            _run_live_arm(fixture, arm2_env, config, staleness=staleness, compare_outcome=cmp_outcome)
                        )

        latency = measure_real_latencies(root_dir, config, corpus_size_override=corpus_size_override)
        gate_summary = evaluate_gates(outcomes, latency, config["gates"])
        return {
            "schema_version": config["schema_version"],
            "benchmark_id": config["benchmark_id"],
            "mode": "dry_run" if dry_run else "live",
            "llm_calls": 0 if dry_run else len(outcomes),
            "executed_at_utc": datetime.now(UTC).isoformat(),
            "product_git_sha": _git_output(REPO_ROOT, "rev-parse", "HEAD"),
            "config_digest": _sha256_json(config),
            "corpus_digest": _sha256_json(corpus),
            "tasks_digest": _sha256_json(tasks),
            "task_count": len(tasks),
            **gate_summary,
            "fixtures": fixture_summaries,
            "outcomes": [asdict(r) for r in outcomes],
        }
    finally:
        if managed_tmp is not None:
            managed_tmp.cleanup()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the A1-v3 Antigravity 3-arm evaluation on pallets/click.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--task-ids", type=str, default=None)
    parser.add_argument("--concurrency", type=int, default=1)
    parser.add_argument("--output", type=Path, default=None)
    parser.add_argument("--work-dir", type=Path, default=None)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--live", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    task_ids = tuple(x.strip() for x in args.task_ids.split(",") if x.strip()) if args.task_ids else None
    report = run_evaluation(
        config_path=args.config,
        task_ids=task_ids,
        dry_run=not args.live,
        work_dir=args.work_dir,
        concurrency=max(1, int(args.concurrency)),
    )
    rendered = json.dumps(report, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
