"""Tests for corpus-grounded recall gating, import latency, staleness checks, and 2k performance."""
from __future__ import annotations

import statistics
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from nexus_memory.domain.models import (
    MemoryInput,
    ReferenceInput,
    RepositoryBinding,
    Scope,
    SearchHit,
    SearchPage,
    TreeEntry,
    VerifiedReference,
)
from nexus_memory.memory import MemoryService
from nexus_memory.recall import (
    assess_hits_staleness,
    extract_terms,
    recall_candidates,
    recall_shortlist,
)
from nexus_memory.storage import SQLiteRepository

REPO_ROOT = Path(__file__).resolve().parents[2]


def _service(tmp_path: Path, name: str = "recall.sqlite3") -> MemoryService:
    return MemoryService(SQLiteRepository(tmp_path / name), Scope("recall-test", "local"))


def _hit(
    memory_id: str,
    *,
    excerpt: str = "body",
    tags: tuple[str, ...] = (),
    lexical_rank: float | None = -3.0,
    references: tuple[VerifiedReference, ...] = (),
) -> SearchHit:
    return SearchHit(
        memory_id=memory_id,
        revision_id=f"rev-{memory_id}",
        kind="decision",
        tags=tags,
        created_at="2026-01-01T00:00:00Z",
        excerpt=excerpt,
        lexical_rank=lexical_rank,
        match_reasons=("body_terms",),
        has_earlier_revisions=False,
        references=references,
    )


def _ref(repo_id: str, path: str, oid: str = "a" * 40, mode: str = "100644") -> VerifiedReference:
    return VerifiedReference(
        repository_id=repo_id,
        commit_oid="c" * 40,
        path=path,
        object_oid=oid,
        entry_type="blob",
        mode=mode,
        checked_at="2026-01-01T00:00:00Z",
    )


def test_import_recall_does_not_load_mcp_or_pydantic() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            (
                "import sys, nexus_memory.recall; "
                "assert 'mcp' not in sys.modules, 'mcp imported'; "
                "assert 'pydantic' not in sys.modules, 'pydantic imported'; "
                "print('ok')"
            ),
        ],
        cwd=REPO_ROOT,
        env={"PYTHONPATH": str(REPO_ROOT / "src")},
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout.strip() == "ok"


def test_extract_terms_separates_code_selectors_and_prose() -> None:
    selectors, prose = extract_terms(
        "Check src/nexus_memory/recall.py and MemoryService.check_paths_at_head() for Maple42 latency"
    )
    assert "src/nexus_memory/recall.py" in selectors
    assert "memoryservice.check_paths_at_head" in selectors
    assert "maple42" in selectors
    assert "latency" in prose
    assert "check" in prose


    assert extract_terms("") == ([], [])
    assert extract_terms("   !!! ???   ") == ([], [])
    assert extract_terms("Explain please ok yes") == ([], [])


def test_recall_candidates_handles_empty_prompts_and_max_hits_zero(tmp_path: Path) -> None:
    service = _service(tmp_path)
    service.record(MemoryInput("Quasarflux turbine protocol"), "k1")
    assert recall_candidates(service, "") == []
    assert recall_shortlist(service, "   ") is None
    assert recall_candidates(service, "Explain please") == []
    assert recall_candidates(service, "Quasarflux turbine", max_hits=0) == []


def test_unrelated_distractors_and_low_idf_overlaps_abstain(tmp_path: Path) -> None:
    service = _service(tmp_path)
    # Seed 40 memories with ubiquitous words ("system", "configuration", "policy") plus 1 specific record.
    for i in range(39):
        service.record(
            MemoryInput(
                f"Standard system configuration policy entry {i} for routine worker logging.",
                kind="observation",
            ),
            f"noise-{i}",
        )
    target = service.record(
        MemoryInput("Calibration: secure the lens assembly with a copper collar.", kind="decision"),
        "target",
    )

    # Completely unrelated distractor
    assert recall_candidates(service, "Explain quantum entanglement in superconductors") == []
    assert recall_shortlist(service, "Explain quantum entanglement in superconductors") is None

    # Noisy low-IDF single-word & multi-word overlaps on ubiquitous words abstain
    assert recall_candidates(service, "Explain system") == []
    assert recall_candidates(service, "What is the system configuration policy?") == []
    assert recall_shortlist(service, "What is the system configuration policy?") == []

    # Single-word overlap on a multi-term prompt abstains even if the one overlapping term is rare
    assert recall_candidates(service, "Inspect copper wiring thermodynamics across buildings") == []

    # Exact rare 1-term prompt recalls when rare, and multi-term rare prompt recalls target
    assert [h.memory_id for h in recall_candidates(service, "Calibration")] == [target.memory_id]
    assert [h.memory_id for h in recall_candidates(service, "How is the lens assembly secured?")] == [
        target.memory_id
    ]


def test_padded_prompt_regression_recalls_target_record(tmp_path: Path) -> None:
    """Regression for Stage B Phase 3: padded instruction prompts must not hide target keywords."""
    service = _service(tmp_path)
    for i in range(25):
        service.record(
            MemoryInput(
                f"Unrelated note {i}: verify claims against current workspace candidates offered earlier.",
                kind="observation",
            ),
            f"pad-noise-{i}",
        )
    target = service.record(
        MemoryInput(
            "Refresh token rotation uses auth_middleware with a 15 minute expiry window.",
            kind="decision",
        ),
        "auth-target",
    )
    prose_target = service.record(
        MemoryInput("Calibration: secure the lens assembly with a copper collar.", kind="decision"),
        "lens-target",
    )

    padded_code = (
        "Use the candidates offered for this prompt if relevant, verify claims against the "
        "current codebase, keep unrelated records out of the answer, and stop retrieving once "
        "answered: how does auth_middleware handle refresh token rotation?"
    )
    assert [h.memory_id for h in recall_candidates(service, padded_code)] == [target.memory_id]

    padded_prose = (
        "Use the candidates offered for this prompt if relevant, verify every claim against "
        "current evidence in the workspace, and keep unrelated records out: "
        "how is the lens assembly secured?"
    )
    assert [h.memory_id for h in recall_candidates(service, padded_prose)] == [prose_target.memory_id]


def test_code_selector_queries_recall_body_tags_and_reference_paths(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    service = _service(tmp_path)

    snake = service.record(
        MemoryInput("Use check_paths_at_head to inspect HEAD blobs without shell loops.", kind="procedure"),
        "snake",
    )
    camel = service.record(
        MemoryInput("MemoryService validates idempotency digests before opening write locks.", kind="decision"),
        "camel",
    )
    tagged = service.record(
        MemoryInput("Keep startup latency minimal for hook invocations.", kind="constraint", tags=("recall_gate",)),
        "tagged",
    )
    referenced_hit = _hit(
        "ref-hit-1",
        excerpt="Token expiry is 15 minutes across all endpoints.",
        lexical_rank=-4.2,
        references=(_ref("repo-1", "src/auth/middleware.py"),),
    )

    assert [h.memory_id for h in recall_candidates(service, "How does check_paths_at_head work?")] == [snake.memory_id]
    assert [h.memory_id for h in recall_candidates(service, "Explain MemoryService digests")] == [camel.memory_id]
    # Unmatched code selector abstains rather than returning prose-only distractors
    assert recall_candidates(service, "How does nonexistent_helper_fn work?") == []

    # Fake service verifying tag and reference-path code_selector matching
    fake_service = SimpleNamespace(
        repository=None,
        search=lambda query: SearchPage(hits=(referenced_hit,), cursor=None, generation=1),
    )
    assert [h.memory_id for h in recall_candidates(fake_service, "Check src/auth/middleware.py for token expiry")] == [
        "ref-hit-1"
    ]
    assert [h.memory_id for h in recall_candidates(fake_service, "Check middleware.py for token expiry")] == [
        "ref-hit-1"
    ]
    assert recall_candidates(fake_service, "Check src/other/unrelated.py for token expiry") == []

    # Tag code_selector matching via fake service
    fake_tag_service = SimpleNamespace(
        repository=None,
        search=lambda query: SearchPage(
            hits=(_hit("tag-hit-1", excerpt="Keep startup latency minimal.", tags=("recall_gate",)),),
            cursor=None,
            generation=1,
        ),
    )
    assert [h.memory_id for h in recall_candidates(fake_tag_service, "Explain recall_gate startup latency")] == [
        "tag-hit-1"
    ]
    assert tagged.memory_id  # ensure seeded record was created cleanly


def test_stage2_top3_cap_and_50pct_tail_pruning(tmp_path: Path) -> None:
    service = _service(tmp_path)
    # Seed corpus so IDF is well-behaved (>= 6 docs)
    for i in range(10):
        service.record(MemoryInput(f"Background filler document {i} about unrelated widgets."), f"bg-{i}")

    strong = []
    for i in range(5):
        r = service.record(
            MemoryInput(f"Quasarflux turbine blade calibration protocol variant {i}."),
            f"strong-{i}",
        )
        strong.append(r.memory_id)

    hits = recall_candidates(service, "quasarflux turbine blade calibration", max_hits=3)
    assert len(hits) == 3
    assert set(h.memory_id for h in hits).issubset(set(strong))

    # Explicit tail pruning verification with controlled BM25 ranks
    top_hit = _hit("m1", excerpt="quasarflux calibration protocol", lexical_rank=-10.0)
    mid_hit = _hit("m2", excerpt="quasarflux calibration", lexical_rank=-5.5)   # 55% >= 50% -> kept
    weak_hit = _hit("m3", excerpt="quasarflux calibration", lexical_rank=-4.5)  # 45% < 50% -> pruned
    fake_service = SimpleNamespace(
        repository=None,
        search=lambda query: SearchPage(hits=(top_hit, mid_hit, weak_hit), cursor=None, generation=1),
    )
    pruned = recall_candidates(fake_service, "quasarflux calibration")
    assert [h.memory_id for h in pruned] == ["m1", "m2"]


def test_assess_hits_staleness_batches_and_classifies_statuses() -> None:
    binding = RepositoryBinding(repository_id="repo-1", object_format="sha1", locator=None)
    hits = [
        _hit("h-current", references=(_ref("repo-1", "a.py", "1" * 40),)),
        _hit("h-stale", references=(_ref("repo-1", "b.py", "2" * 40),)),
        _hit("h-missing", references=(_ref("repo-1", "c.py", "3" * 40),)),
        _hit("h-noref", references=()),
        _hit("h-foreign", references=(_ref("repo-other", "a.py", "1" * 40),)),
        _hit(
            "h-multi",
            references=(
                _ref("repo-1", "a.py", "1" * 40),  # duplicate path across hits
                _ref("repo-1", "b.py", "2" * 40),  # stale
            ),
        ),
    ]

    calls: list[tuple[list[str], float]] = []

    class FakeVerifier:
        def check_paths_at_head(self, paths, *, timeout=0.15):
            calls.append((list(paths), timeout))
            return (
                "h" * 40,
                {
                    "a.py": TreeEntry("100644", "blob", "1" * 40, "a.py"),
                    "b.py": TreeEntry("100644", "blob", "9" * 40, "b.py"),
                    "c.py": None,
                },
            )

    result = assess_hits_staleness(hits, binding, FakeVerifier(), timeout=0.12)
    assert len(calls) == 1
    assert calls[0] == (["a.py", "b.py", "c.py"], 0.12)
    assert result == {
        "h-current": "current",
        "h-stale": "stale",
        "h-missing": "missing",
        "h-noref": "unchecked",
        "h-foreign": "unchecked",
        "h-multi": "stale",
    }

    # Fail-open edge cases
    assert assess_hits_staleness(hits, None, FakeVerifier()) == {h.memory_id: "unchecked" for h in hits}
    assert assess_hits_staleness(hits, binding, None) == {h.memory_id: "unchecked" for h in hits}
    assert assess_hits_staleness(hits, binding, object()) == {h.memory_id: "unchecked" for h in hits}

    class NoneVerifier:
        def check_paths_at_head(self, paths, *, timeout=0.15):
            return None

    assert assess_hits_staleness(hits, binding, NoneVerifier()) == {h.memory_id: "unchecked" for h in hits}

    class RaisingVerifier:
        def check_paths_at_head(self, paths, *, timeout=0.15):
            raise TimeoutError("timed out")

    assert assess_hits_staleness(hits, binding, RaisingVerifier()) == {h.memory_id: "unchecked" for h in hits}


def test_warm_recall_latency_at_2000_memories_within_budget(tmp_path: Path) -> None:
    service = _service(tmp_path, "bench2k.sqlite3")
    for i in range(2000):
        common = "system configuration policy service worker" if i % 2 == 0 else "runtime deployment pipeline module"
        rare = f"shard_{i % 400} unit_{i % 250}"
        special = "quasarflux_engine refresh_token_ttl" if i == 1337 else ""
        service.record(MemoryInput(f"Decision {i}: {common} {rare} {special}"), f"k-{i}")

    prompts = [
        "Use the candidates offered for this prompt: how does quasarflux_engine set refresh_token_ttl?",
        "What is the system configuration policy?",
        "Completely unrelated distractor words alpha beta gamma delta",
    ]
    # Warm up SQLite page cache
    for p in prompts:
        recall_candidates(service, p)

    latencies_ms: list[float] = []
    for _ in range(10):
        for p in prompts:
            start = time.perf_counter()
            recall_candidates(service, p)
            latencies_ms.append((time.perf_counter() - start) * 1000.0)

    latencies_ms.sort()
    p95 = latencies_ms[int(0.95 * len(latencies_ms))]
    median = statistics.median(latencies_ms)
    assert p95 < 29.9, f"Warm 2k recall p95={p95:.2f}ms (median={median:.2f}ms) exceeded 29.9ms budget"


def test_extract_terms_splits_signature_punctuation() -> None:
    selectors, prose = extract_terms(
        "In click, add format_diagnostic_header(exc: ClickException) -> str for CLI errors."
    )
    assert "format_diagnostic_header" in selectors
    assert "clickexception" in selectors
    assert all("(" not in s and ")" not in s and ":" not in s for s in selectors)
    assert "cli" in prose and "errors" in prose


def test_feature_addition_prompt_with_new_identifier_recalls_via_strong_prose(tmp_path: Path) -> None:
    service = _service(tmp_path, "feature.sqlite3")
    target = service.record(
        MemoryInput(
            "Constraint: Environment variable lookup keys normalize parameter names using double underscores.",
            kind="constraint",
            tags=("core", "envvar"),
        ),
        "target",
    )
    for idx in range(10):
        service.record(
            MemoryInput(f"Unrelated subsystem_{idx} handles HTTP proxy header timeouts cleanly.", kind="observation"),
            f"bg-{idx}",
        )

    hits = recall_candidates(
        service,
        "Add a helper function normalize_envvar_key(name: str) -> str implementing strict environment variable parameter lookup.",
    )
    assert [h.memory_id for h in hits] == [target.memory_id]
