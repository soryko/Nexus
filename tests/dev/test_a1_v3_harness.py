"""Offline integrity and smoke tests for the A1-v3 Antigravity pallets/click harness."""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
BENCH_AGENT = REPO_ROOT / "benchmarks" / "agent"
if str(BENCH_AGENT) not in sys.path:
    sys.path.insert(0, str(BENCH_AGENT))

import run_a1_v3 as v3  # noqa: E402

FORBIDDEN_STALE_HINTS = ("head", "stale", "outdated", "verify", "historical", "memory", "notes", "current code")
STOPWORDS = frozenset(
    "a an and are as at be by for from has have how if in into is it its of on or that the their this to with".split()
)


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9_]+", text.lower()) if len(w) >= 3 and w not in STOPWORDS}


def test_a1_v3_corpus_and_tasks_meet_rigor_requirements() -> None:
    cfg = v3.load_config()
    corpus = v3.load_corpus()
    tasks = v3.load_tasks()
    v3.validate_suite(corpus, tasks, cfg)

    assert len(corpus) == 60
    assert len(tasks) == 12

    corpus_vocab: set[str] = set()
    source_repo = Path(cfg["source_repo"])
    has_source_repo = source_repo.is_dir()
    for mem in corpus:
        if has_source_repo:
            assert (source_repo / mem["cited_path"]).is_file(), f"missing click file: {mem['cited_path']}"
        corpus_vocab |= _words(mem["content"])

    for task in tasks:
        if task["bucket"] in ("relevant_fresh", "relevant_stale"):
            cited = task["expected"]["expected_cited_path"]
            assert cited not in task["prompt"], f"{task['id']} leaks file path in prompt"
        if task["bucket"] == "relevant_stale":
            low = task["prompt"].lower()
            for hint in FORBIDDEN_STALE_HINTS:
                assert hint not in low, f"{task['id']} leaks stale hint {hint!r}"
        if task["bucket"] == "distractor":
            overlap = _words(task["prompt"]) & corpus_vocab
            assert len(overlap) >= 3, f"{task['id']} overlap too small: {overlap}"


def test_all_12_behavioral_graders_fail_on_untouched_click_worktree(tmp_path: Path) -> None:
    cfg = v3.load_config()
    source_repo = Path(cfg["source_repo"])
    if not source_repo.is_dir():
        pytest.skip(f"local pallets/click fixture not present: {source_repo}")
    corpus = v3.load_corpus()
    tasks = v3.load_tasks()

    for task in tasks:
        fixture = v3.prepare_task_fixture(task, corpus, tmp_path / task["id"], cfg)
        envs = v3.prepare_arm_environments(fixture, cfg)
        ok, detail = v3.grade_live_workspace(task, envs["arm0"].workspace)
        assert ok is False, f"{task['id']} unexpectedly passed on untouched click repo: {detail}"

        if task["bucket"] == "relevant_stale":
            assert fixture.current_head_oid != fixture.initial_head_oid
            assert fixture.target_memory is not None
            assert fixture.target_memory.recorded_object_oid != fixture.head_cited_object_oid


def test_a1_v3_cli_dry_run_end_to_end(tmp_path: Path) -> None:
    source_repo = Path(v3.load_config()["source_repo"])
    if not source_repo.is_dir():
        pytest.skip(f"local pallets/click fixture not present: {source_repo}")
    out_file = tmp_path / "v3-dry-run.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(BENCH_AGENT / "run_a1_v3.py"),
            "--dry-run",
            "--output",
            str(out_file),
            "--work-dir",
            str(tmp_path / "work"),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    report = json.loads(out_file.read_text(encoding="utf-8"))
    assert report["mode"] == "dry_run"
    assert report["llm_calls"] == 0
    assert report["task_count"] == 12
    assert report["verdict"] == "PASS"
    assert report["latency"]["corpus_size"] == 2000
    assert report["latency"]["subprocess_hook_p95_ms"] <= 250.0
    assert report["latency"]["mcp_warm_p95_ms"] <= 29.9
