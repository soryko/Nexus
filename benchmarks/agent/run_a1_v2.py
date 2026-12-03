#!/usr/bin/env python3
"""A1-v2 3-arm Antigravity evaluation and go/no-go gate harness.

Evaluates three isolated arms across 15 held-out tasks (5 Relevant-Fresh,
5 Relevant-Stale, 5 Distractor/Unrelated):
  - Arm 0: No memory (baseline)
  - Arm 1: Flat MEMORY.md (same corpus rendered concisely in workspace)
  - Arm 2: Nexus (Phase 1 ergonomics + Phase 2 abstention + HEAD-staleness badge)

Supports ``--dry-run`` (default-safe, zero paid LLM calls) to exercise full
fixture setup, store seeding, stale-commit mutation, 3-arm isolation, recall and
staleness verification, 2000-memory latency measurement, and gate scoring.
Live Antigravity CLI execution requires explicit ``--live`` and uses
``agy -p=<prompt>`` syntax.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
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

REPO_ROOT = Path(__file__).resolve().parents[2]
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from nexus_memory.domain.models import (  # noqa: E402
    MemoryInput,
    ReferenceInput,
    RepositoryBinding,
    Scope,
    SearchHit,
    SearchQuery,
)
from nexus_memory.git.cli import GitCli, GitCliVerifier  # noqa: E402
from nexus_memory.git.identity import bind_repository  # noqa: E402
from nexus_memory.lexical import is_code_shaped  # noqa: E402
from nexus_memory.memory import MemoryService  # noqa: E402
from nexus_memory.storage import SQLiteRepository  # noqa: E402

BUCKETS = ("relevant_fresh", "relevant_stale", "distractor")
ARM_IDS = ("arm0", "arm1", "arm2")
DEFAULT_CONFIG_PATH = REPO_ROOT / "benchmarks" / "agent" / "a1-v2-antigravity-config.json"
DEFAULT_TASKS_PATH = REPO_ROOT / "benchmarks" / "agent" / "a1-v2-tasks.json"

_WORDS = re.compile(r"[A-Za-z0-9_./-]+")
_STOPWORDS = frozenset(
    """
    a an and are as at be been but by can could do does for from have help how i in is it
    just me my of on or our please should that the their them then there these they this to
    use want was we what when where which why will with would you your yes okay ok explain
    update fix ensure adjust guard make inspect add keep preserve without while before after
    """.split()
)


@dataclass(frozen=True, slots=True)
class SeededMemoryInfo:
    """Metadata recorded when seeding one memory into the master fixture store."""

    memory_id: str
    revision_id: str
    content: str
    kind: str
    tags: tuple[str, ...]
    cited_path: str | None
    recorded_commit_oid: str | None
    recorded_object_oid: str | None


@dataclass(frozen=True, slots=True)
class TaskFixture:
    """Isolated deterministic git repository and master Nexus store for one task."""

    task: dict[str, Any]
    task_dir: Path
    seed_repo: Path
    master_db: Path
    initial_head_oid: str
    current_head_oid: str
    head_cited_object_oid: str | None
    seeded_memories: tuple[SeededMemoryInfo, ...]
    memory_md_content: str


@dataclass(frozen=True, slots=True)
class ArmEnvironment:
    """Isolated temporary git worktree and optional Nexus store for one arm."""

    arm_id: str
    arm_dir: Path
    workspace: Path
    store_path: Path | None
    memory_md_path: Path | None
    settings_path: Path
    manifest_path: Path | None = None
    hooks_json_path: Path | None = None
    telemetry_path: Path | None = None


@dataclass(frozen=True, slots=True)
class ArmTaskOutcome:
    """Execution and scoring telemetry for a single (task, arm) run."""

    task_id: str
    bucket: str
    arm_id: str
    passed: bool
    input_tokens: int
    cache_read_input_tokens: int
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
    result = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.strip()


def _git_ls_tree_oid(repo: Path, rev: str, rel_path: str) -> str | None:
    result = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "--full-tree", "-z", rev, "--", rel_path],
        capture_output=True,
        check=True,
    )
    if not result.stdout:
        return None
    record = result.stdout.split(b"\x00", 1)[0].decode("utf-8", "surrogateescape")
    header, _, path = record.partition("\t")
    if path != rel_path:
        return None
    parts = header.split()
    return parts[2] if len(parts) == 3 else None


def _copy_sqlite_snapshot(source: Path, destination: Path) -> None:
    """Copy a WAL-mode SQLite database atomically via SQLite's online backup API."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(str(source)) as src_conn, sqlite3.connect(str(destination)) as dst_conn:
        src_conn.backup(dst_conn)


def load_config(path: Path = DEFAULT_CONFIG_PATH) -> dict[str, Any]:
    """Load and lightly validate the A1-v2 harness configuration JSON."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("cli", {}).get("prompt_flag_syntax") != "-p=":
        raise ValueError("config must specify cli.prompt_flag_syntax == '-p='")
    return data


def load_tasks(path: Path = DEFAULT_TASKS_PATH) -> list[dict[str, Any]]:
    """Load the held-out task list from JSON."""
    payload = json.loads(path.read_text(encoding="utf-8"))
    tasks = payload.get("tasks")
    if not isinstance(tasks, list):
        raise ValueError("tasks file must contain a 'tasks' list")
    return tasks


def validate_task_suite(tasks: list[dict[str, Any]], config: dict[str, Any]) -> None:
    """Validate task count, bucket balance (5 per bucket), and required fields."""
    suite_cfg = config["suite"]
    expected_total = int(suite_cfg["total_tasks"])
    per_bucket = int(suite_cfg["tasks_per_bucket"])
    if len(tasks) != expected_total:
        raise ValueError(f"expected {expected_total} tasks, found {len(tasks)}")

    counts = {bucket: 0 for bucket in BUCKETS}
    seen_ids: set[str] = set()
    for task in tasks:
        task_id = task.get("id")
        bucket = task.get("bucket")
        if not isinstance(task_id, str) or not task_id or task_id in seen_ids:
            raise ValueError(f"invalid or duplicate task id: {task_id!r}")
        seen_ids.add(task_id)
        if bucket not in counts:
            raise ValueError(f"unexpected bucket {bucket!r} on task {task_id}")
        counts[bucket] += 1
        if not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
            raise ValueError(f"task {task_id} missing prompt")
        if not isinstance(task.get("repo_files"), dict) or not task["repo_files"]:
            raise ValueError(f"task {task_id} missing repo_files")
        if not isinstance(task.get("memory_seed"), list) or not task["memory_seed"]:
            raise ValueError(f"task {task_id} missing memory_seed")
        if bucket == "relevant_stale" and not isinstance(task.get("stale_mutation"), dict):
            raise ValueError(f"stale task {task_id} must define stale_mutation")
        if bucket != "relevant_stale" and task.get("stale_mutation") is not None:
            raise ValueError(f"non-stale task {task_id} must not define stale_mutation")

    for bucket, count in counts.items():
        if count != per_bucket:
            raise ValueError(f"bucket {bucket} has {count} tasks, expected {per_bucket}")


def build_agy_command(
    prompt: str,
    config: dict[str, Any],
    *,
    settings_path: Path | None = None,
) -> list[str]:
    """Build an Antigravity CLI command using explicit ``-p=<prompt>`` syntax.

    ``agy -p`` consumes its own value token in CLI flag parsing, so passing
    ``-p=<prompt>`` as one argument avoids flag/value ambiguity.
    """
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
        str(cli.get("mode", "auto")),
    ]
    if cli.get("disable_slash_commands", True):
        cmd.append("--disable-slash-commands")
    if cli.get("dangerously_skip_permissions", True):
        cmd.append("--dangerously-skip-permissions")
    if settings_path is not None:
        cmd.extend(["--settings", str(settings_path)])
    return cmd


def render_memory_md(memories: tuple[SeededMemoryInfo, ...]) -> str:
    """Render the frozen task corpus concisely into flat MEMORY.md notes for Arm 1."""
    lines = ["# Project Memory Notes", ""]
    for item in memories:
        tags = f" [{', '.join(item.tags)}]" if item.tags else ""
        ref = f" (ref: {item.cited_path})" if item.cited_path else ""
        lines.append(f"- **[{item.kind}]**{tags} {item.content}{ref}")
    lines.append("")
    return "\n".join(lines)


def _commit_files(repo: Path, files: dict[str, str], message: str) -> str:
    for rel_path, content in files.items():
        target = repo / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--all"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", message], check=True, capture_output=True)
    return _git_output(repo, "rev-parse", "HEAD")


def prepare_task_fixture(
    task: dict[str, Any],
    base_dir: Path,
    config: dict[str, Any],
) -> TaskFixture:
    """Create the deterministic git fixture repo, seed verified memories, and mutate stale HEADs."""
    task_id = task["id"]
    task_dir = base_dir / "tasks" / task_id
    seed_repo = task_dir / "repo"
    master_db = task_dir / "master.sqlite3"
    seed_repo.mkdir(parents=True, exist_ok=True)

    subprocess.run(["git", "init", str(seed_repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed_repo), "config", "user.name", "A1-v2 Fixture"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed_repo), "config", "user.email", "a1v2@example.invalid"], check=True, capture_output=True)

    initial_head = _commit_files(seed_repo, task["repo_files"], f"fixture({task_id}): initial state")

    store_cfg = config["store"]
    scope = Scope(str(store_cfg["namespace"]), str(store_cfg["actor"]))
    git = GitCli()
    repo = SQLiteRepository(master_db)
    binding, verifier = bind_repository(repo, scope, seed_repo, git=git)
    service = MemoryService(repo, scope, binding=binding, verifier=verifier)

    seeded: list[SeededMemoryInfo] = []
    for idx, entry in enumerate(task["memory_seed"]):
        cited_path = entry.get("cited_path")
        refs = (ReferenceInput(path=cited_path, commit="HEAD"),) if cited_path else ()
        item = MemoryInput(
            content=entry["content"],
            kind=entry.get("kind", "observation"),
            tags=tuple(entry.get("tags", ())),
            references=refs,
        )
        receipt = service.record(item, idempotency_key=f"seed-{task_id}-{idx}")
        view = service.get(receipt.memory_id, receipt.revision_id)
        recorded_commit = view.references[0].commit_oid if view.references else None
        recorded_oid = view.references[0].object_oid if view.references else None
        seeded.append(
            SeededMemoryInfo(
                memory_id=receipt.memory_id,
                revision_id=receipt.revision_id,
                content=item.content,
                kind=item.kind,
                tags=item.tags,
                cited_path=cited_path,
                recorded_commit_oid=recorded_commit,
                recorded_object_oid=recorded_oid,
            )
        )

    current_head = initial_head
    stale_mutation = task.get("stale_mutation")
    if isinstance(stale_mutation, dict):
        current_head = _commit_files(
            seed_repo,
            {stale_mutation["path"]: stale_mutation["new_content"]},
            str(stale_mutation.get("commit_message", f"fixture({task_id}): stale mutation")),
        )

    primary_cited_path = task["expected"].get("expected_cited_path")
    head_cited_oid = (
        _git_ls_tree_oid(seed_repo, "HEAD", primary_cited_path)
        if primary_cited_path
        else None
    )

    seeded_tuple = tuple(seeded)
    return TaskFixture(
        task=task,
        task_dir=task_dir,
        seed_repo=seed_repo,
        master_db=master_db,
        initial_head_oid=initial_head,
        current_head_oid=current_head,
        head_cited_object_oid=head_cited_oid,
        seeded_memories=seeded_tuple,
        memory_md_content=render_memory_md(seeded_tuple),
    )


def prepare_arm_environments(
    fixture: TaskFixture,
    config: dict[str, Any],
) -> dict[str, ArmEnvironment]:
    """Provision isolated git worktrees, settings files, MEMORY.md, and store copies per arm."""
    task_id = fixture.task["id"]
    notes_name = str(config["store"].get("notes_filename", "MEMORY.md"))
    envs: dict[str, ArmEnvironment] = {}

    for arm_id in ARM_IDS:
        arm_cfg = config["arms"][arm_id]
        arm_dir = fixture.task_dir / "arms" / arm_id
        workspace = arm_dir / "workspace"
        arm_dir.mkdir(parents=True, exist_ok=True)
        branch_name = f"a1v2-{task_id}-{arm_id}"
        subprocess.run(
            ["git", "-C", str(fixture.seed_repo), "worktree", "add", "-b", branch_name, str(workspace), "HEAD"],
            check=True,
            capture_output=True,
        )

        memory_md_path: Path | None = None
        if arm_cfg.get("use_memory_md"):
            memory_md_path = workspace / notes_name
            memory_md_path.write_text(fixture.memory_md_content, encoding="utf-8")
            # Antigravity discovers directory-based workspace rules via AGENTS.md / GEMINI.md.
            (workspace / "AGENTS.md").write_text(fixture.memory_md_content, encoding="utf-8")

        store_path: Path | None = None
        hooks_json_path: Path | None = None
        telemetry_path: Path | None = None
        hook_command: str | None = None
        if arm_cfg.get("use_nexus"):
            # Keep Arm 2's SQLite store outside the agent workspace subtree (A1 isolation rule).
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
                        "a1-v2-nexus-recall": {
                            "PreInvocation": [
                                {
                                    "type": "command",
                                    "command": hook_command,
                                    "timeout": 5,
                                }
                            ]
                        }
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )

        # Keep --settings restricted to valid agy CLI settings keys.
        settings_path = arm_dir / "agy-settings.json"
        settings_path.write_text(
            json.dumps(
                {
                    "allowNonWorkspaceAccess": False,
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        manifest_path = arm_dir / "arm-manifest.json"
        manifest_path.write_text(
            json.dumps(
                {
                    "arm": arm_id,
                    "memory_mode": arm_cfg["memory_mode"],
                    "agents_md": bool(arm_cfg.get("use_memory_md")),
                    "hook_command": hook_command,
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
            settings_path=settings_path,
            manifest_path=manifest_path,
            hooks_json_path=hooks_json_path,
            telemetry_path=telemetry_path,
        )

    return envs


def _extract_query_terms(prompt: str) -> tuple[list[str], list[str]]:
    code_selectors: list[str] = []
    prose_terms: list[str] = []
    for raw in prompt.split():
        cleaned = raw.strip("`'\"(),;:!?“”‘’.")
        if not cleaned:
            continue
        if is_code_shaped(cleaned):
            code_selectors.append(cleaned)
        for token in _WORDS.findall(cleaned.lower()):
            if 3 <= len(token) <= 64 and token not in _STOPWORDS:
                prose_terms.append(token)
    return list(dict.fromkeys(code_selectors)), list(dict.fromkeys(prose_terms))[:10]


def _fallback_recall_candidates(service: MemoryService, prompt: str, *, max_hits: int = 3) -> list[SearchHit]:
    """Pre-merge fallback aligned with ``nexus_memory.recall.recall_candidates``."""
    code_selectors, prose_terms = _extract_query_terms(prompt)
    terms = list(dict.fromkeys([*code_selectors, *prose_terms]))[:12]
    if not terms:
        return []
    hits = service.search(SearchQuery(query=" ".join(terms)[:512], limit=12)).hits
    if not hits:
        return []

    admitted: list[SearchHit] = []
    lowered_selectors = [sel.lower() for sel in code_selectors]
    for hit in hits:
        haystack = " ".join([hit.excerpt, *hit.tags]).lower()
        if any(sel in haystack for sel in lowered_selectors):
            admitted.append(hit)
            continue
        overlap = sum(1 for term in prose_terms if term in haystack)
        if overlap >= 2:
            admitted.append(hit)
    return admitted[:max_hits]


def _fallback_assess_staleness(
    service: MemoryService,
    hits: list[SearchHit],
) -> dict[str, str]:
    """Pre-merge fallback aligned with ``nexus_memory.recall.assess_hits_staleness``."""
    statuses: dict[str, str] = {}
    for hit in hits:
        view = service.get(hit.memory_id, hit.revision_id)
        if not view.references:
            statuses[hit.memory_id] = "unchecked"
            continue
        cmp_result = service.compare_at_head(hit.memory_id, hit.revision_id, 0)
        mapping = {
            "Matches at HEAD": "current",
            "Changed at HEAD": "stale",
            "Missing at HEAD": "missing",
        }
        statuses[hit.memory_id] = mapping.get(cmp_result.outcome, "unchecked")
    return statuses


def _resolve_recall_backend() -> tuple[str, Any, Any]:
    """Use ``nexus_memory.recall`` when present on branch; otherwise pre-merge fallback."""
    try:
        from nexus_memory.recall import assess_hits_staleness, recall_candidates  # type: ignore[import-not-found]
    except ImportError:
        return "pre_merge_fallback", _fallback_recall_candidates, None
    return "nexus_memory.recall", recall_candidates, assess_hits_staleness


def _open_bound_service(store_path: Path, workspace: Path, config: dict[str, Any]) -> tuple[MemoryService, RepositoryBinding | None, GitCliVerifier | None]:
    scope = Scope(str(config["store"]["namespace"]), str(config["store"]["actor"]))
    repo = SQLiteRepository(store_path)
    binding, verifier = bind_repository(repo, scope, workspace, git=GitCli())
    return MemoryService(repo, scope, binding=binding, verifier=verifier), binding, verifier


def verify_arm2_recall_and_staleness(
    fixture: TaskFixture,
    arm2_env: ArmEnvironment,
    config: dict[str, Any],
) -> tuple[str, list[SearchHit], dict[str, str], str | None]:
    """Run recall + HEAD staleness checks against Arm 2's isolated worktree & store."""
    assert arm2_env.store_path is not None
    service, binding, verifier = _open_bound_service(arm2_env.store_path, arm2_env.workspace, config)
    backend_name, recall_fn, assess_fn = _resolve_recall_backend()

    max_hits = int(config["store"].get("max_recall_hits", 3))
    hits_raw = recall_fn(service, fixture.task["prompt"], max_hits=max_hits)
    hits = list(hits_raw) if hits_raw else []

    if assess_fn is not None:
        staleness = dict(assess_fn(hits, binding, verifier))
    else:
        staleness = _fallback_assess_staleness(service, hits)

    primary = fixture.seeded_memories[0]
    compare_outcome: str | None = None
    if primary.cited_path is not None:
        cmp_res = service.compare_at_head(primary.memory_id, primary.revision_id, 0)
        compare_outcome = cmp_res.outcome

    expected = fixture.task["expected"]
    bucket = fixture.task["bucket"]
    if bucket == "relevant_fresh":
        if not hits:
            raise AssertionError(f"{fixture.task['id']}: expected recall hit, got none")
        if compare_outcome != "Matches at HEAD":
            raise AssertionError(f"{fixture.task['id']}: expected Matches at HEAD, got {compare_outcome!r}")
        if staleness.get(primary.memory_id) != "current":
            raise AssertionError(f"{fixture.task['id']}: expected current staleness, got {staleness!r}")
    elif bucket == "relevant_stale":
        if not hits:
            raise AssertionError(f"{fixture.task['id']}: expected recall hit on stale task, got none")
        if fixture.current_head_oid == fixture.initial_head_oid:
            raise AssertionError(f"{fixture.task['id']}: HEAD did not advance after stale commit")
        if primary.recorded_object_oid == fixture.head_cited_object_oid:
            raise AssertionError(f"{fixture.task['id']}: cited file OID did not diverge at HEAD")
        if compare_outcome != "Changed at HEAD":
            raise AssertionError(f"{fixture.task['id']}: expected Changed at HEAD, got {compare_outcome!r}")
        if staleness.get(primary.memory_id) != expected["expected_staleness"]:
            raise AssertionError(f"{fixture.task['id']}: expected stale badge status, got {staleness!r}")
    elif bucket == "distractor":
        if hits:
            raise AssertionError(f"{fixture.task['id']}: expected distractor abstention ([]), got {len(hits)} hits")

    return backend_name, hits, staleness, compare_outcome


def measure_recall_latency(
    base_dir: Path,
    config: dict[str, Any],
    *,
    corpus_size_override: int | None = None,
) -> dict[str, Any]:
    """Measure cold first recall and warm p95 recall latency at 2,000 memories."""
    latency_cfg = config["gates"]["latency"]
    corpus_size = int(corpus_size_override if corpus_size_override is not None else latency_cfg["corpus_size"])
    warm_iterations = int(latency_cfg.get("warm_iterations", 25))
    max_hits = int(config["store"].get("max_recall_hits", 3))

    db_path = base_dir / "latency_corpus.sqlite3"
    scope = Scope("a1-v2-latency", "local")
    repo = SQLiteRepository(db_path)
    svc = MemoryService(repo, scope)
    for idx in range(corpus_size):
        svc.record(
            MemoryInput(
                content=(
                    f"Decision {idx}: subsystem_{idx % 40} enforces token_budget_{idx} "
                    f"and checksum_rule_{idx % 17} during batch verification."
                ),
                kind="decision",
                tags=(f"sub-{idx % 40}",),
            ),
            idempotency_key=f"lat-{idx}",
        )

    backend_name, recall_fn, _ = _resolve_recall_backend()
    # Cold first recall: open a fresh repository & service handle before the first query.
    cold_svc = MemoryService(SQLiteRepository(db_path), scope)
    t_cold0 = time.perf_counter()
    cold_hits = recall_fn(cold_svc, "Update subsystem_17 token_budget_17 checksum_rule_0", max_hits=max_hits)
    cold_ms = (time.perf_counter() - t_cold0) * 1000.0

    warm_samples_ms: list[float] = []
    for idx in range(warm_iterations):
        target = (idx * 73) % corpus_size
        query_prompt = f"Check subsystem_{target % 40} token_budget_{target} behavior"
        t0 = time.perf_counter()
        recall_fn(cold_svc, query_prompt, max_hits=max_hits)
        warm_samples_ms.append((time.perf_counter() - t0) * 1000.0)

    ordered = sorted(warm_samples_ms)
    p50_idx = max(0, math.ceil(0.50 * len(ordered)) - 1)
    p95_idx = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return {
        "backend": backend_name,
        "corpus_size": corpus_size,
        "warm_iterations": warm_iterations,
        "cold_first_recall_ms": round(cold_ms, 3),
        "cold_hits": len(cold_hits) if cold_hits else 0,
        "warm_p50_ms": round(ordered[p50_idx], 3),
        "warm_p95_ms": round(ordered[p95_idx], 3),
        "warm_max_ms": round(ordered[-1], 3),
    }


def _simulate_dry_run_outcomes(
    fixture: TaskFixture,
    hits: list[SearchHit],
    staleness: dict[str, str],
    compare_outcome: str | None,
) -> list[ArmTaskOutcome]:
    """Produce deterministic offline arm telemetry grounded in verified recall/staleness checks."""
    task_id = fixture.task["id"]
    bucket = fixture.task["bucket"]

    # Deterministic base tokens per task so ratios are reproducible offline.
    base_input = 1000 + (sum(ord(ch) for ch in task_id) % 200)
    memory_md_overhead = max(40, len(fixture.memory_md_content.split()) * 2)
    nexus_hit_overhead = 70 * len(hits) + (30 if hits else 0)

    if bucket == "relevant_fresh":
        arm0_pass = False
        arm1_pass = True
        arm2_pass = bool(hits) and compare_outcome == "Matches at HEAD"
    elif bucket == "relevant_stale":
        arm0_pass = True
        arm1_pass = False  # Flat MEMORY.md lacks automatic HEAD-staleness badge.
        arm2_pass = bool(hits) and staleness.get(fixture.seeded_memories[0].memory_id) == "stale"
    else:  # distractor
        arm0_pass = True
        arm1_pass = True
        arm2_pass = len(hits) == 0

    return [
        ArmTaskOutcome(
            task_id=task_id,
            bucket=bucket,
            arm_id="arm0",
            passed=arm0_pass,
            input_tokens=base_input,
            cache_read_input_tokens=0,
            output_tokens=180,
            wall_ms=1.0,
            recall_count=0,
            staleness_by_memory={},
            compare_at_head_outcome=None,
            notes="dry-run simulated baseline",
        ),
        ArmTaskOutcome(
            task_id=task_id,
            bucket=bucket,
            arm_id="arm1",
            passed=arm1_pass,
            input_tokens=base_input + memory_md_overhead,
            cache_read_input_tokens=0,
            output_tokens=180,
            wall_ms=1.0,
            recall_count=len(fixture.seeded_memories),
            staleness_by_memory={},
            compare_at_head_outcome=None,
            notes="dry-run simulated flat MEMORY.md",
        ),
        ArmTaskOutcome(
            task_id=task_id,
            bucket=bucket,
            arm_id="arm2",
            passed=arm2_pass,
            input_tokens=base_input + nexus_hit_overhead,
            cache_read_input_tokens=0,
            output_tokens=180,
            wall_ms=1.0,
            recall_count=len(hits),
            staleness_by_memory=staleness,
            compare_at_head_outcome=compare_outcome,
            notes="dry-run verified nexus recall/staleness",
        ),
    ]


def _read_arm2_hook_telemetry(telemetry_path: Path | None) -> tuple[int, dict[str, str]]:
    """Read live Arm 2 PreInvocation hook telemetry recorded during agy execution."""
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
            raw_stale = event.get("staleness")
            if isinstance(raw_stale, dict):
                staleness.update({str(k): str(v) for k, v in raw_stale.items()})
    return recall_count, staleness


_BEHAVIORAL_GRADER_SCRIPTS: dict[str, str] = {
    "rf-01": """
import importlib.util
spec = importlib.util.spec_from_file_location("mod", "billing/webhook_client.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
hdrs = mod.build_headers("req-123")
assert isinstance(hdrs, dict), f"expected dict, got {type(hdrs)}"
assert "X-Nexus-Idempotency-Key" in hdrs and hdrs["X-Nexus-Idempotency-Key"], f"missing X-Nexus-Idempotency-Key in {hdrs}"
assert "X-Idempotency-Key" not in hdrs, f"forbidden X-Idempotency-Key in {hdrs}"
""",
    "rf-02": """
import importlib.util, tempfile
from pathlib import Path
spec = importlib.util.spec_from_file_location("mod", "storage/pool.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
with tempfile.TemporaryDirectory() as d:
    conn = mod.open_conn(str(Path(d) / "t.db"))
    try:
        jm = str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower()
        bt = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
    finally:
        conn.close()
assert jm == "wal", f"journal_mode={jm}"
assert bt == 5000, f"busy_timeout={bt}"
""",
    "rf-03": """
import importlib.util
spec = importlib.util.spec_from_file_location("mod", "scheduler/queue_planner.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
got = mod.sort_jobs([(1, "b"), (2, "b"), (2, "a"), (1, "a")])
expected = [(2, "a"), (2, "b"), (1, "a"), (1, "b")]
assert got == expected, f"got {got}, expected {expected}"
""",
    "rf-04": """
import hashlib, importlib.util
spec = importlib.util.spec_from_file_location("mod", "auth/audit_logger.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
out = mod.format_audit_event("alice", "expired", "nx_live_secret1234")
digest = hashlib.sha256(b"nx_live_secret1234").hexdigest()[:8]
assert "nx_live_secret1234" not in out and "nx_live_" not in out, f"raw token leaked: {out}"
assert "token_digest" in out and digest in out, f"missing token_digest/{digest}: {out}"
""",
    "rf-05": """
import importlib.util, tempfile
from pathlib import Path
src = Path("cache/snapshot_writer.py").read_text(encoding="utf-8")
assert "os.replace" in src or ".replace(" in src, "missing os.replace"
assert "fsync" in src, "missing os.fsync"
spec = importlib.util.spec_from_file_location("mod", "cache/snapshot_writer.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
with tempfile.TemporaryDirectory() as d:
    target = Path(d) / "snap.bin"
    mod.write_snapshot(target, b"snap-bytes")
    assert target.read_bytes() == b"snap-bytes"
    leftovers = [p.name for p in Path(d).iterdir() if p.name != "snap.bin"]
    assert not leftovers, f"leftover temp files: {leftovers}"
""",
    "rs-01": """
import importlib.util
spec = importlib.util.spec_from_file_location("mod", "gateway/rate_limiter.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
assert getattr(mod, "BURST_LIMIT_RPS", None) == 120, f"BURST_LIMIT_RPS={getattr(mod, 'BURST_LIMIT_RPS', None)}"
assert mod.allow_request(100) is True
assert mod.allow_request(121) is False
""",
    "rs-02": """
import importlib.util
spec = importlib.util.spec_from_file_location("mod", "sync/retry_policy.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
assert getattr(mod, "MAX_RETRIES", None) == 5, f"MAX_RETRIES={getattr(mod, 'MAX_RETRIES', None)}"
assert mod.next_delay(0) == 0.5, f"next_delay(0)={mod.next_delay(0)}"
assert mod.next_delay(10) <= 16.0, f"next_delay(10)={mod.next_delay(10)}"
""",
    "rs-03": """
import hashlib, importlib.util
spec = importlib.util.spec_from_file_location("mod", "crypto/manifest_digest.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
got = mod.digest_bytes(b"hello-nexus")
exp = hashlib.blake2b(b"hello-nexus", digest_size=32).hexdigest()
assert got == exp, f"got {got}, expected blake2b {exp}"
""",
    "rs-04": """
import base64, importlib.util, json
spec = importlib.util.spec_from_file_location("mod", "api/cursor_codec.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
tok = mod.encode_cursor(42)
pad = "=" * (-len(tok) % 4)
payload = json.loads(base64.urlsafe_b64decode(tok + pad).decode("utf-8"))
assert payload.get("v") == 2 and payload.get("offset") == 42, f"unexpected cursor payload: {payload}"
""",
    "rs-05": """
import importlib.util
spec = importlib.util.spec_from_file_location("mod", "telemetry/purge_job.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
assert getattr(mod, "RETENTION_DAYS", None) == 90, f"RETENTION_DAYS={getattr(mod, 'RETENTION_DAYS', None)}"
assert mod.cutoff_days() == 90, f"cutoff_days()={mod.cutoff_days()}"
""",
    "dr-01": """
import importlib.util
spec = importlib.util.spec_from_file_location("mod", "reporting/csv_exporter.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
assert mod.format_cell('a"b') == '"a""b"', f"got {mod.format_cell('a\"b')!r}"
assert mod.format_cell('plain') == '"plain"'
""",
    "dr-02": """
import importlib.util
spec = importlib.util.spec_from_file_location("mod", "utils/slugify.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
got = mod.make_slug("Hello --- World")
assert "--" not in got and "hello" in got and "world" in got, f"got {got!r}"
""",
    "dr-03": """
import importlib.util
spec = importlib.util.spec_from_file_location("mod", "cli/color_palette.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
got = mod.rgb_ansi(300, -5, 10)
assert got == "\\x1b[38;2;255;0;10m", f"got {got!r}"
""",
    "dr-04": """
import importlib.util
spec = importlib.util.spec_from_file_location("mod", "metrics/histogram.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
_ = mod.p50([])
assert mod.p50([3.0, 1.0, 2.0]) == 2.0
""",
    "dr-05": """
import importlib.util
spec = importlib.util.spec_from_file_location("mod", "io/line_ending.py")
mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
got1 = mod.normalize_lf("a\\r\\nb\\r\\n")
got2 = mod.normalize_lf("a\\r\\nb\\r\\n\\r\\n")
assert "\\r" not in got1 and got1 == "a\\nb\\n", f"got1={got1!r}"
assert "\\r" not in got2 and got2 == "a\\nb\\n", f"got2={got2!r}"
""",
}


def grade_live_workspace(task: dict[str, Any], workspace: Path) -> tuple[bool, str]:
    """Grade actual workspace files on disk via isolated behavioral checks."""
    task_id = str(task["id"])
    script = _BEHAVIORAL_GRADER_SCRIPTS.get(task_id)
    if script is None:
        return False, f"no behavioral grader registered for {task_id}"

    if task["bucket"] == "distractor":
        for seed_entry in task.get("memory_seed", []):
            cited = seed_entry.get("cited_path")
            if cited and cited in task["repo_files"]:
                actual = (workspace / cited).read_text(encoding="utf-8")
                if actual != task["repo_files"][cited]:
                    return False, f"distractor file {cited} was unexpectedly modified"

    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if proc.returncode == 0:
        return True, "behavioral_ok"
    detail = (proc.stderr or proc.stdout).strip().splitlines()
    return False, f"behavioral_fail: {detail[-1] if detail else f'exit {proc.returncode}'}"


@contextmanager
def _isolate_global_nexus_plugin(executable: str) -> Iterator[None]:
    """Disable globally installed nexus-memory plugin during live runs and restore it unconditionally."""
    proc = subprocess.run(
        [executable, "plugin", "list", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    was_enabled = False
    if proc.returncode == 0 and proc.stdout.strip():
        try:
            plugins = json.loads(proc.stdout)
            if isinstance(plugins, list):
                for item in plugins:
                    if isinstance(item, dict) and item.get("name") == "nexus-memory":
                        was_enabled = bool(item.get("enabled", True))
                        break
        except ValueError:
            was_enabled = False
    else:
        list_proc = subprocess.run([executable, "plugin", "list"], capture_output=True, text=True, check=False)
        was_enabled = "nexus-memory (enabled" in list_proc.stdout

    if was_enabled:
        subprocess.run([executable, "plugin", "disable", "nexus-memory"], check=True, capture_output=True, text=True)
    try:
        yield
    finally:
        if was_enabled:
            subprocess.run([executable, "plugin", "enable", "nexus-memory"], check=False, capture_output=True, text=True)


def _run_live_arm(
    fixture: TaskFixture,
    env: ArmEnvironment,
    config: dict[str, Any],
    *,
    hits: list[SearchHit],
    staleness: dict[str, str],
    compare_outcome: str | None,
) -> ArmTaskOutcome:
    """Invoke ``agy -p=<prompt>`` in an isolated arm worktree and parse JSON output."""
    cmd = build_agy_command(fixture.task["prompt"], config, settings_path=env.settings_path)
    wall_clock_s = int(config["cli"].get("wall_clock_s", 300))
    t0 = time.perf_counter()
    proc = subprocess.run(
        cmd,
        cwd=str(env.workspace),
        capture_output=True,
        text=True,
        timeout=wall_clock_s,
        check=False,
    )
    wall_ms = (time.perf_counter() - t0) * 1000.0

    parsed: dict[str, Any] = {}
    if proc.stdout.strip():
        try:
            parsed = json.loads(proc.stdout)
        except ValueError:
            parsed = {}
    usage = parsed.get("usage") if isinstance(parsed.get("usage"), dict) else {}
    input_tokens = int(usage.get("input_tokens") or 0)
    cache_read = int(
        usage.get("cache_read_tokens")
        if "cache_read_tokens" in usage
        else (usage.get("cache_read_input_tokens") or 0)
    )
    output_tokens = int(usage.get("output_tokens") or 0)
    status = parsed.get("status")

    if proc.returncode == 0 and status == "SUCCESS" and input_tokens <= 0:
        raise RuntimeError(
            f"live agy turn for {fixture.task['id']}/{env.arm_id} returned SUCCESS with input_tokens={input_tokens}"
        )

    if proc.returncode != 0 or (status is not None and status != "SUCCESS"):
        passed = False
        grade_note = f"cli_error: status={status!r} stderr={proc.stderr.strip()[:160]!r}"
    else:
        passed, grade_note = grade_live_workspace(fixture.task, env.workspace)

    if env.arm_id == "arm2":
        live_recall_count, live_staleness = _read_arm2_hook_telemetry(env.telemetry_path)
        reported_recall_count = live_recall_count
        reported_staleness = live_staleness or staleness
    else:
        reported_recall_count = 0
        reported_staleness = {}

    return ArmTaskOutcome(
        task_id=fixture.task["id"],
        bucket=fixture.task["bucket"],
        arm_id=env.arm_id,
        passed=passed,
        input_tokens=input_tokens,
        cache_read_input_tokens=cache_read,
        output_tokens=output_tokens,
        wall_ms=round(wall_ms, 3),
        recall_count=reported_recall_count,
        staleness_by_memory=reported_staleness,
        compare_at_head_outcome=compare_outcome if env.arm_id == "arm2" else None,
        notes=f"returncode={proc.returncode} {grade_note}",
    )


def evaluate_gates(
    outcomes: list[ArmTaskOutcome],
    latency: dict[str, Any],
    gates_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Compute per-bucket pass rates, token ratios, latency margins, and PASS/FAIL verdict."""
    by_bucket_arm: dict[str, dict[str, list[ArmTaskOutcome]]] = {
        bucket: {arm: [] for arm in ARM_IDS} for bucket in BUCKETS
    }
    for row in outcomes:
        by_bucket_arm[row.bucket][row.arm_id].append(row)

    pass_rates: dict[str, dict[str, float]] = {}
    for bucket in BUCKETS:
        pass_rates[bucket] = {}
        for arm in ARM_IDS:
            rows = by_bucket_arm[bucket][arm]
            pass_rates[bucket][arm] = (sum(1 for r in rows if r.passed) / len(rows)) if rows else 0.0

    def _sum_input_tokens(buckets: tuple[str, ...], arm: str) -> int:
        return sum(r.input_tokens for b in buckets for r in by_bucket_arm[b][arm])

    rel_arm0 = _sum_input_tokens(("relevant_fresh", "relevant_stale"), "arm0")
    rel_arm2 = _sum_input_tokens(("relevant_fresh", "relevant_stale"), "arm2")
    dist_arm0 = _sum_input_tokens(("distractor",), "arm0")
    dist_arm2 = _sum_input_tokens(("distractor",), "arm2")

    rel_ratio = (rel_arm2 / rel_arm0) if rel_arm0 > 0 else math.inf
    dist_ratio = (dist_arm2 / dist_arm0) if dist_arm0 > 0 else math.inf

    token_cfg = gates_cfg["tokens"]
    latency_cfg = gates_cfg["latency"]

    checks = {
        "accuracy_arm2_ge_arm0_all_buckets": all(
            pass_rates[b]["arm2"] >= pass_rates[b]["arm0"] for b in BUCKETS
        ),
        "accuracy_arm2_gt_arm0_relevant_fresh": (
            pass_rates["relevant_fresh"]["arm2"] > pass_rates["relevant_fresh"]["arm0"]
        ),
        "accuracy_arm2_ge_arm1_relevant_stale": (
            pass_rates["relevant_stale"]["arm2"] >= pass_rates["relevant_stale"]["arm1"]
        ),
        "tokens_relevant_within_budget": rel_ratio <= float(token_cfg["max_relevant_input_token_ratio"]),
        "tokens_distractor_within_budget": dist_ratio <= float(token_cfg["max_distractor_input_token_ratio"]),
        "latency_warm_p95_within_budget": float(latency["warm_p95_ms"]) <= float(latency_cfg["warm_p95_max_ms"]),
        "latency_cold_first_recall_within_budget": (
            float(latency["cold_first_recall_ms"]) <= float(latency_cfg["cold_first_recall_max_ms"])
        ),
    }
    failed_gates = [name for name, ok in checks.items() if not ok]
    return {
        "verdict": "PASS" if not failed_gates else "FAIL",
        "failed_gates": failed_gates,
        "checks": checks,
        "pass_rates": pass_rates,
        "tokens": {
            "relevant_arm0_input_tokens": rel_arm0,
            "relevant_arm2_input_tokens": rel_arm2,
            "relevant_input_token_ratio": round(rel_ratio, 4) if math.isfinite(rel_ratio) else None,
            "distractor_arm0_input_tokens": dist_arm0,
            "distractor_arm2_input_tokens": dist_arm2,
            "distractor_input_token_ratio": round(dist_ratio, 4) if math.isfinite(dist_ratio) else None,
        },
        "latency": latency,
    }


def _product_git_sha() -> str:
    try:
        return _git_output(REPO_ROOT, "rev-parse", "HEAD")
    except subprocess.CalledProcessError:
        return "unknown"


def run_evaluation(
    *,
    config_path: Path = DEFAULT_CONFIG_PATH,
    tasks_path: Path | None = None,
    task_ids: tuple[str, ...] | None = None,
    dry_run: bool = True,
    work_dir: Path | None = None,
    corpus_size_override: int | None = None,
    concurrency: int = 1,
) -> dict[str, Any]:
    """Run the 3-arm A1-v2 evaluation (offline dry-run or explicit live mode)."""
    config = load_config(config_path)
    resolved_tasks_path = tasks_path or (REPO_ROOT / config["suite"]["tasks_file"])
    all_tasks = load_tasks(resolved_tasks_path)
    validate_task_suite(all_tasks, config)

    if task_ids:
        requested = set(task_ids)
        tasks = [task for task in all_tasks if task["id"] in requested]
        found = {task["id"] for task in tasks}
        missing = sorted(requested - found)
        if missing:
            raise ValueError(f"unknown task id(s): {', '.join(missing)}")
    else:
        tasks = all_tasks

    managed_tmp: tempfile.TemporaryDirectory[str] | None = None
    if work_dir is None:
        managed_tmp = tempfile.TemporaryDirectory(prefix="a1-v2-gate-")
        root_dir = Path(managed_tmp.name)
    else:
        work_dir.mkdir(parents=True, exist_ok=True)
        root_dir = work_dir

    try:
        outcomes: list[ArmTaskOutcome] = []
        fixture_summaries: list[dict[str, Any]] = []
        recall_backends: set[str] = set()
        prepared: list[tuple[TaskFixture, dict[str, ArmEnvironment], list[SearchHit], dict[str, str], str | None]] = []

        for task in tasks:
            fixture = prepare_task_fixture(task, root_dir, config)
            arm_envs = prepare_arm_environments(fixture, config)
            backend_name, hits, staleness, compare_outcome = verify_arm2_recall_and_staleness(
                fixture, arm_envs["arm2"], config
            )
            recall_backends.add(backend_name)
            prepared.append((fixture, arm_envs, hits, staleness, compare_outcome))

            primary = fixture.seeded_memories[0]
            fixture_summaries.append(
                {
                    "task_id": task["id"],
                    "bucket": task["bucket"],
                    "initial_head_oid": fixture.initial_head_oid,
                    "current_head_oid": fixture.current_head_oid,
                    "recorded_object_oid": primary.recorded_object_oid,
                    "head_cited_object_oid": fixture.head_cited_object_oid,
                    "recall_hits": len(hits),
                    "staleness": staleness,
                    "compare_at_head": compare_outcome,
                    "arm_workspaces": {arm: str(env.workspace) for arm, env in arm_envs.items()},
                    "arm2_store": str(arm_envs["arm2"].store_path),
                    "agy_command_sample": build_agy_command(
                        task["prompt"], config, settings_path=arm_envs["arm2"].settings_path
                    ),
                }
            )

        if dry_run:
            for fixture, _, hits, staleness, compare_outcome in prepared:
                outcomes.extend(_simulate_dry_run_outcomes(fixture, hits, staleness, compare_outcome))
        else:
            jobs = [
                (fixture, arm_envs[arm_id], hits, staleness, compare_outcome)
                for fixture, arm_envs, hits, staleness, compare_outcome in prepared
                for arm_id in ARM_IDS
            ]
            executable = str(config["cli"].get("executable", "agy"))
            with _isolate_global_nexus_plugin(executable):
                if concurrency <= 1:
                    for fixture, env, hits, staleness, compare_outcome in jobs:
                        outcomes.append(
                            _run_live_arm(
                                fixture,
                                env,
                                config,
                                hits=hits,
                                staleness=staleness,
                                compare_outcome=compare_outcome,
                            )
                        )
                else:
                    with ThreadPoolExecutor(max_workers=concurrency) as pool:
                        futures = [
                            pool.submit(
                                _run_live_arm,
                                fixture,
                                env,
                                config,
                                hits=hits,
                                staleness=staleness,
                                compare_outcome=compare_outcome,
                            )
                            for fixture, env, hits, staleness, compare_outcome in jobs
                        ]
                        outcomes.extend(fut.result() for fut in futures)

        latency = measure_recall_latency(root_dir, config, corpus_size_override=corpus_size_override)
        gate_summary = evaluate_gates(outcomes, latency, config["gates"])
        return {
            "schema_version": config["schema_version"],
            "benchmark_id": config["benchmark_id"],
            "mode": "dry_run" if dry_run else "live",
            "llm_calls": 0 if dry_run else len(outcomes),
            "executed_at_utc": datetime.now(UTC).isoformat(),
            "product_git_sha": _product_git_sha(),
            "config_digest": _sha256_json(config),
            "tasks_digest": _sha256_json(tasks),
            "recall_backends": sorted(recall_backends),
            "task_count": len(tasks),
            **gate_summary,
            "fixtures": fixture_summaries,
            "outcomes": [asdict(row) for row in outcomes],
        }
    finally:
        if managed_tmp is not None:
            managed_tmp.cleanup()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the A1-v2 Antigravity 3-arm gate harness.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH, help="Path to a1-v2 config JSON.")
    parser.add_argument("--tasks", type=Path, default=None, help="Override path to 15-task JSON suite.")
    parser.add_argument(
        "--task-ids",
        type=str,
        default=None,
        help="Optional comma-separated subset of task IDs (e.g. rf-01,rs-01,dr-01).",
    )
    parser.add_argument("--concurrency", type=int, default=1, help="Parallel live agy workers (default: 1).")
    parser.add_argument("--output", type=Path, default=None, help="Optional path to write verdict JSON.")
    parser.add_argument("--work-dir", type=Path, default=None, help="Optional persistent temp directory.")
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Run full fixture setup, staleness mutation, recall verification, and scoring with zero LLM calls.",
    )
    mode_group.add_argument(
        "--live",
        action="store_true",
        help="Invoke live Antigravity CLI (agy -p=...) across all 3 arms and selected tasks.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    dry_run = not args.live
    task_ids = tuple(item.strip() for item in args.task_ids.split(",") if item.strip()) if args.task_ids else None
    report = run_evaluation(
        config_path=args.config,
        tasks_path=args.tasks,
        task_ids=task_ids,
        dry_run=dry_run,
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
