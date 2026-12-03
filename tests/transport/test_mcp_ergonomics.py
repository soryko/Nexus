"""Tests for MCP ergonomics: patch revise, optional idempotency keys, field-level validation, budget, and staleness."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client, StdioServerParameters

from nexus_memory.domain.errors import IdempotencyConflict, InvalidInput, RevisionConflict, VerificationUnavailable
from nexus_memory.domain.models import (
    PATCH_DIGEST_VERSION,
    UNSET,
    MemoryInput,
    MemoryPatch,
    ReferenceInput,
    Scope,
    TreeEntry,
)
from nexus_memory.memory import MemoryService
from nexus_memory.storage import SQLiteRepository
from nexus_memory.transport.mcp_server import (
    INSTRUCTIONS,
    _EXPLICIT,
    SafeToolValidation,
    create_server,
)

PROJECT_ROOT = Path(__file__).parents[2]
BASELINE_AUTONOMOUS_BUDGET = 4827
BASELINE_EXPLICIT_BUDGET = 3612
OID1 = "1" * 40
OID2 = "2" * 40
BLOB1 = "a" * 40
BLOB2 = "b" * 40


def _server(db: Path, *extra: str) -> StdioServerParameters:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", "nexus_memory", "--namespace", "ergonomics-test", "--db", str(db), *extra],
        env=env,
        cwd=PROJECT_ROOT,
    )


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


def _init_repo(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Test")
    (path / "src").mkdir()
    (path / "src" / "a.py").write_text("print('a')\n")
    (path / "src" / "b.py").write_text("print('b')\n")
    _git(path, "add", ".")
    _git(path, "commit", "-qm", "initial")
    return path


class _StalenessVerifier:
    """Fake verifier implementing check_paths_at_head alongside the core verification methods."""

    def __init__(
        self,
        *,
        commits: dict[str, str] | None = None,
        trees: dict[tuple[str, str], tuple[TreeEntry, ...]] | None = None,
        head_result: tuple[str, dict[str, TreeEntry | None]] | None = None,
        head_error: Exception | None = None,
    ) -> None:
        self.commits = dict(commits or {"HEAD": OID1})
        self.trees = dict(trees or {})
        self.head_result = head_result
        self.head_error = head_error
        self.tree_calls = 0
        self.head_calls: list[list[str]] = []

    def check_identity(self) -> None:
        return None

    def resolve_commit(self, spec: str) -> str | None:
        return self.commits.get(spec, spec if len(spec) == 40 else None)

    def check_entry_object(self, entry: TreeEntry) -> None:
        return None

    def tree_entries(self, commit_oid: str, path: str) -> tuple[TreeEntry, ...]:
        self.tree_calls += 1
        return self.trees.get((commit_oid, path), ())

    def check_paths_at_head(
        self, paths: list[str] | tuple[str, ...], *, timeout: float = 0.15
    ) -> tuple[str, dict[str, TreeEntry | None]] | None:
        self.head_calls.append(list(paths))
        if self.head_error is not None:
            raise self.head_error
        return self.head_result


def test_patch_revise_core_semantics_and_g1_g2(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite3"
    store = SQLiteRepository(db)
    scope = Scope("patch-ns", "local")
    verifier = _StalenessVerifier(
        commits={"HEAD": OID1},
        trees={
            (OID1, "src/a.py"): (TreeEntry("100644", "blob", BLOB1, "src/a.py"),),
            (OID1, "src/b.py"): (TreeEntry("100644", "blob", BLOB2, "src/b.py"),),
        },
        head_result=(OID1, {"src/a.py": TreeEntry("100644", "blob", BLOB1, "src/a.py")}),
    )
    binding = store.bind_checkout(scope, "tok", None, "sha1")
    svc = MemoryService(store, scope, binding, verifier)

    with pytest.raises(InvalidInput, match="at least one field"):
        MemoryPatch()

    created = svc.record(
        MemoryInput(
            content="Initial decision",
            kind="decision",
            tags=("auth", "space/backend", "space/legacy/sub"),
            source_uri="https://example.invalid/pr/1",
            snapshot="v1",
            references=(ReferenceInput("src/a.py"),),
        ),
        "rec-1",
    )
    assert verifier.tree_calls == 1

    # 1. Retag / change space without resending content, kind, source_uri, snapshot, or references.
    r2 = svc.revise_patch(
        created.memory_id,
        created.revision_id,
        MemoryPatch(space="security"),
        "patch-space",
    )
    assert verifier.tree_calls == 1  # No git re-verification when references is UNSET.
    v2 = svc.get(created.memory_id)
    assert v2.content == "Initial decision"
    assert v2.kind == "decision"
    assert v2.tags == ("auth", "space/legacy/sub", "space/security")
    assert v2.source_uri == "https://example.invalid/pr/1"
    assert v2.snapshot == "v1"
    assert len(v2.references) == 1 and v2.references[0].path == "src/a.py"
    assert v2.staleness == "current"

    # 2. Update content preserving tags, space, source_uri, snapshot, and references.
    r3 = svc.revise_patch(
        created.memory_id,
        r2.revision_id,
        MemoryPatch(content="Updated decision"),
        "patch-content",
    )
    assert verifier.tree_calls == 1
    v3 = svc.get(created.memory_id)
    assert v3.content == "Updated decision"
    assert v3.tags == ("auth", "space/legacy/sub", "space/security")
    assert len(v3.references) == 1

    # 3. G1: Retrying an earlier key AFTER a later revision immediately replays the original receipt.
    assert svc.revise_patch(created.memory_id, created.revision_id, MemoryPatch(space="security"), "patch-space") == r2

    # 4. Same idempotency key with a different patch (e.g., UNSET vs explicit clear) raises IdempotencyConflict.
    with pytest.raises(IdempotencyConflict):
        svc.revise_patch(created.memory_id, created.revision_id, MemoryPatch(space=None), "patch-space")

    # 5. Stale expected_revision_id raises RevisionConflict.
    with pytest.raises(RevisionConflict):
        svc.revise_patch(created.memory_id, created.revision_id, MemoryPatch(content="stale"), "patch-stale")

    # 6. Explicit clears: space=None preserves other tags; source_uri=None; snapshot=None; references=(); tags=().
    r4 = svc.revise_patch(
        created.memory_id,
        r3.revision_id,
        MemoryPatch(space=None, source_uri=None, snapshot=None, references=()),
        "patch-clear-fields",
    )
    v4 = svc.get(created.memory_id)
    assert v4.tags == ("auth", "space/legacy/sub")
    assert v4.source_uri is None
    assert v4.snapshot is None
    assert v4.references == ()
    assert v4.staleness == "unchecked"

    r5 = svc.revise_patch(created.memory_id, r4.revision_id, MemoryPatch(tags=()), "patch-clear-tags")
    assert svc.get(created.memory_id).tags == ()

    # 7. Updating references verifies only the new references; digest version 3 recorded.
    r6 = svc.revise_patch(
        created.memory_id,
        r5.revision_id,
        MemoryPatch(references=(ReferenceInput("src/b.py"),)),
        "patch-new-ref",
    )
    assert verifier.tree_calls == 2
    assert [ref.path for ref in svc.get(created.memory_id).references] == ["src/b.py"]
    assert r6.operation == "revise"

    with store._connect() as conn:
        versions = conn.execute(
            "SELECT digest_version FROM receipts WHERE idempotency_key=?", ("patch-new-ref",)
        ).fetchall()
        assert versions == [(PATCH_DIGEST_VERSION,)]


def test_patch_revise_g1_replay_with_references_never_touches_git(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite3"
    store = SQLiteRepository(db)
    scope = Scope("g1-refs", "local")
    verifier = _StalenessVerifier(
        commits={"HEAD": OID1},
        trees={(OID1, "src/a.py"): (TreeEntry("100644", "blob", BLOB1, "src/a.py"),)},
    )
    binding = store.bind_checkout(scope, "tok", None, "sha1")
    svc = MemoryService(store, scope, binding, verifier)
    first = svc.record(MemoryInput("Base"), "k0")

    patch = MemoryPatch(references=(ReferenceInput("src/a.py"),))
    r2 = svc.revise_patch(first.memory_id, first.revision_id, patch, "k-ref-patch")
    svc.revise_patch(first.memory_id, r2.revision_id, MemoryPatch(content="Moved head"), "k-move")

    # Even with verification unavailable (verifier=None) and head moved past r2, replay returns r2!
    detached = MemoryService(store, scope, None, None)
    assert detached.revise_patch(first.memory_id, first.revision_id, patch, "k-ref-patch") == r2
    with pytest.raises(VerificationUnavailable):
        detached.revise_patch(first.memory_id, first.revision_id, patch, "k-new-key")


def test_assess_staleness_states_and_fail_open(tmp_path: Path) -> None:
    db = tmp_path / "memory.sqlite3"
    store = SQLiteRepository(db)
    scope = Scope("stale-ns", "local")
    binding = store.bind_checkout(scope, "tok", None, "sha1")

    initial_verifier = _StalenessVerifier(
        commits={"HEAD": OID1},
        trees={
            (OID1, "src/a.py"): (TreeEntry("100644", "blob", BLOB1, "src/a.py"),),
            (OID1, "src/b.py"): (TreeEntry("100644", "blob", BLOB2, "src/b.py"),),
        },
    )
    writer = MemoryService(store, scope, binding, initial_verifier)
    plain = writer.record(MemoryInput("No refs"), "plain")
    with_refs = writer.record(
        MemoryInput("Two refs", references=(ReferenceInput("src/a.py"), ReferenceInput("src/b.py"))),
        "two-refs",
    )

    # No references -> unchecked
    assert writer.get(plain.memory_id).staleness == "unchecked"

    # Unbound or no verifier or absent check_paths_at_head -> unchecked
    assert MemoryService(store, scope, None, initial_verifier).get(with_refs.memory_id).staleness == "unchecked"
    assert MemoryService(store, scope, binding, None).get(with_refs.memory_id).staleness == "unchecked"
    assert writer.get(with_refs.memory_id).staleness == "unchecked"  # head_result=None -> unchecked

    # Mismatched repository_id -> unchecked
    other_binding = store.bind_checkout(scope, "other-tok", None, "sha1")
    assert MemoryService(store, scope, other_binding, initial_verifier).get(with_refs.memory_id).staleness == "unchecked"

    # Error from check_paths_at_head -> fails open to unchecked
    err_verifier = _StalenessVerifier(head_error=OSError("git crashed"))
    assert MemoryService(store, scope, binding, err_verifier).get(with_refs.memory_id).staleness == "unchecked"

    # Current (including executable bit change 100644 -> 100755 with same OID)
    current_verifier = _StalenessVerifier(
        head_result=(
            OID2,
            {
                "src/a.py": TreeEntry("100755", "blob", BLOB1, "src/a.py"),
                "src/b.py": TreeEntry("100644", "blob", BLOB2, "src/b.py"),
            },
        )
    )
    assert MemoryService(store, scope, binding, current_verifier).get(with_refs.memory_id).staleness == "current"

    # Stale on object_oid mismatch, entry_type mismatch, or unsupported mode
    for bad_entry in (
        TreeEntry("100644", "blob", "f" * 40, "src/a.py"),
        TreeEntry("100644", "tree", BLOB1, "src/a.py"),
        TreeEntry("120000", "blob", BLOB1, "src/a.py"),
    ):
        stale_verifier = _StalenessVerifier(
            head_result=(
                OID2,
                {
                    "src/a.py": bad_entry,
                    "src/b.py": TreeEntry("100644", "blob", BLOB2, "src/b.py"),
                },
            )
        )
        assert MemoryService(store, scope, binding, stale_verifier).get(with_refs.memory_id).staleness == "stale"

    # Missing takes precedence when any path is None at HEAD even if another is stale
    missing_verifier = _StalenessVerifier(
        head_result=(
            OID2,
            {
                "src/a.py": TreeEntry("100644", "blob", "f" * 40, "src/a.py"),
                "src/b.py": None,
            },
        )
    )
    assert MemoryService(store, scope, binding, missing_verifier).get(with_refs.memory_id).staleness == "missing"


def test_mcp_patch_revise_optional_keys_and_validation_errors(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path / "repo")
    db = tmp_path / "memory.sqlite3"

    async def scenario() -> None:
        async with Client(_server(db, "--repo", str(repo))) as client:
            listed = await client.list_tools()
            tools = {tool.name: tool for tool in listed.tools}

            # Clean JSON Schema: no sentinel noise, minimal required fields
            assert set(tools["record"].input_schema.get("required", [])) == {"content"}
            assert set(tools["revise"].input_schema.get("required", [])) == {"memory_id", "expected_revision_id"}
            assert set(tools["forget"].input_schema.get("required", [])) == {"memory_id", "expected_revision_id"}
            revise_schema_text = json.dumps(tools["revise"].input_schema)
            assert "Unset" not in revise_schema_text and "UNSET" not in revise_schema_text

            # Omitted idempotency_key succeeds on record
            rec = await client.call_tool(
                "record",
                {
                    "content": "Initial body",
                    "kind": "decision",
                    "tags": ["alpha", "beta"],
                    "source_uri": "https://example.invalid/doc",
                    "snapshot": "snap-1",
                    "space": "core",
                    "references": [{"path": "src/a.py"}],
                },
            )
            assert not rec.is_error, rec.content
            mid = rec.structured_content["memory_id"]
            rev1 = rec.structured_content["revision_id"]

            # Retag via revise without resending content, kind, source_uri, snapshot, or references;
            # also omit idempotency_key.
            rev_tags = await client.call_tool(
                "revise",
                {"memory_id": mid, "expected_revision_id": rev1, "space": "api"},
            )
            assert not rev_tags.is_error, rev_tags.content
            rev2 = rev_tags.structured_content["revision_id"]

            got2 = (await client.call_tool("get", {"memory_id": mid})).structured_content
            assert got2["content"] == "Initial body"
            assert got2["kind"] == "decision"
            assert got2["tags"] == ["alpha", "beta", "space/api"]
            assert got2["source_uri"] == "https://example.invalid/doc"
            assert got2["snapshot"] == "snap-1"
            assert [r["path"] for r in got2["references"]] == ["src/a.py"]
            assert got2["staleness"] in {"current", "unchecked"}  # "current" once check_paths_at_head lands

            # Update only content; tags/space/source_uri/snapshot/references stay intact.
            rev_body = await client.call_tool(
                "revise",
                {"memory_id": mid, "expected_revision_id": rev2, "content": "Updated body"},
            )
            assert not rev_body.is_error, rev_body.content
            rev3 = rev_body.structured_content["revision_id"]
            got3 = (await client.call_tool("get", {"memory_id": mid})).structured_content
            assert got3["content"] == "Updated body"
            assert got3["tags"] == ["alpha", "beta", "space/api"]
            assert [r["path"] for r in got3["references"]] == ["src/a.py"]

            # Empty patch rejected
            empty_patch = await client.call_tool(
                "revise",
                {"memory_id": mid, "expected_revision_id": rev3},
            )
            assert empty_patch.is_error
            assert "invalid_input:" in empty_patch.content[0].text
            assert "at least one field" in empty_patch.content[0].text

            # Explicit null content rejected (not treated as omitted)
            null_content = await client.call_tool(
                "revise",
                {"memory_id": mid, "expected_revision_id": rev3, "content": None},
            )
            assert null_content.is_error
            assert "invalid_input:" in null_content.content[0].text

            # Explicit null kind rejected (not treated as omitted)
            null_kind = await client.call_tool(
                "revise",
                {"memory_id": mid, "expected_revision_id": rev3, "kind": None},
            )
            assert null_kind.is_error
            assert "invalid_input:" in null_kind.content[0].text

            # Retag via tags=[] preserves non-tags fields; explicit idempotency_key=None works
            retagged = await client.call_tool(
                "revise",
                {
                    "memory_id": mid,
                    "expected_revision_id": rev3,
                    "tags": ["gamma"],
                    "idempotency_key": None,
                },
            )
            assert not retagged.is_error, retagged.content
            rev3b = retagged.structured_content["revision_id"]
            got3b = (await client.call_tool("get", {"memory_id": mid})).structured_content
            assert got3b["content"] == "Updated body"
            assert got3b["kind"] == "decision"
            assert got3b["tags"] == ["gamma"]
            assert [r["path"] for r in got3b["references"]] == ["src/a.py"]

            # Explicit clears: source_uri=None, space=None, references=[]
            cleared = await client.call_tool(
                "revise",
                {
                    "memory_id": mid,
                    "expected_revision_id": rev3b,
                    "source_uri": None,
                    "space": None,
                    "references": [],
                    "idempotency_key": "explicit-clear-key",
                },
            )
            assert not cleared.is_error, cleared.content
            rev4 = cleared.structured_content["revision_id"]
            got4 = (await client.call_tool("get", {"memory_id": mid})).structured_content
            assert got4["source_uri"] is None
            assert got4["tags"] == ["gamma"]
            assert got4["references"] == []

            # Clear tags=[]
            cleared_tags = await client.call_tool(
                "revise",
                {"memory_id": mid, "expected_revision_id": rev4, "tags": []},
            )
            assert not cleared_tags.is_error, cleared_tags.content
            rev5 = cleared_tags.structured_content["revision_id"]
            assert (await client.call_tool("get", {"memory_id": mid})).structured_content["tags"] == []

            # G1 retry of explicit-clear-key AFTER rev5 replays rev4
            replay = await client.call_tool(
                "revise",
                {
                    "memory_id": mid,
                    "expected_revision_id": rev3b,
                    "source_uri": None,
                    "space": None,
                    "references": [],
                    "idempotency_key": "explicit-clear-key",
                },
            )
            assert not replay.is_error
            assert replay.structured_content == cleared.structured_content

            # Conflict with same key and different patch
            conflict = await client.call_tool(
                "revise",
                {
                    "memory_id": mid,
                    "expected_revision_id": rev3b,
                    "source_uri": None,
                    "references": [],
                    "idempotency_key": "explicit-clear-key",
                },
            )
            assert conflict.is_error
            assert "idempotency_conflict:" in conflict.content[0].text

            # Omitted idempotency_key succeeds on forget
            forgot = await client.call_tool(
                "forget",
                {"memory_id": mid, "expected_revision_id": rev5},
            )
            assert not forgot.is_error, forgot.content

            # Field-level validation errors without leaking SENSITIVE_INVALID_BODY
            bad_type = await client.call_tool(
                "record",
                {"content": "SENSITIVE_INVALID_BODY", "tags": "not-an-array"},
            )
            assert bad_type.is_error
            err_text = bad_type.content[0].text
            assert err_text.startswith("invalid_input: tags (")
            assert "SENSITIVE_INVALID_BODY" not in err_text
            assert "not-an-array" not in err_text

            bad_kind = await client.call_tool(
                "record",
                {"content": "SENSITIVE_INVALID_BODY", "kind": "SENSITIVE_KIND_VALUE", "idempotency_key": ""},
            )
            assert bad_kind.is_error
            kind_text = bad_kind.content[0].text
            assert "invalid_input:" in kind_text
            assert "kind (literal_error)" in kind_text
            assert "idempotency_key (string_too_short)" in kind_text
            assert "SENSITIVE_INVALID_BODY" not in kind_text
            assert "SENSITIVE_KIND_VALUE" not in kind_text

            bad_ref = await client.call_tool(
                "record",
                {
                    "content": "SENSITIVE_INVALID_BODY",
                    "references": [{"path": "src/a.py", "repo": "SENSITIVE_REPO"}],
                },
            )
            assert bad_ref.is_error
            ref_text = bad_ref.content[0].text
            assert "references.0.repo (extra_forbidden)" in ref_text
            assert "SENSITIVE_INVALID_BODY" not in ref_text
            assert "SENSITIVE_REPO" not in ref_text

            unexpected = await client.call_tool(
                "record",
                {"content": "SENSITIVE_INVALID_BODY", "zebra": 1, "alpha": 2},
            )
            assert unexpected.is_error
            assert unexpected.content[0].text == "invalid_input: unexpected field(s): alpha, zebra"
            assert "SENSITIVE_INVALID_BODY" not in unexpected.content[0].text

    anyio.run(scenario)


def test_safe_tool_validation_fallback_for_unexpected_exceptions() -> None:
    validation = SafeToolValidation()

    class _BoomCtx:
        method = "tools/call"
        params: dict[str, Any] = {"name": "record", "arguments": {"content": "SENSITIVE_INVALID_BODY"}}

    async def boom(_ctx: Any) -> Any:
        raise RuntimeError("SENSITIVE_INVALID_BODY leaked in exception")

    result = anyio.run(validation.__call__, _BoomCtx(), boom)
    assert result.is_error is True
    assert result.content[0].text == "invalid_input: invalid tool arguments"


def test_mcp_get_exposes_advisory_staleness_badge_and_revise_skips_reverify(tmp_path: Path) -> None:
    store = SQLiteRepository(tmp_path / "m.sqlite3")
    scope = Scope("mcp-stale", "local")
    binding = store.bind_checkout(scope, "tok", None, "sha1")
    verifier = _StalenessVerifier(
        commits={"HEAD": OID1},
        trees={(OID1, "src/a.py"): (TreeEntry("100644", "blob", BLOB1, "src/a.py"),)},
        head_result=(OID1, {"src/a.py": TreeEntry("100644", "blob", BLOB1, "src/a.py")}),
    )
    svc = MemoryService(store, scope, binding, verifier)
    srv = create_server(svc)

    async def scenario() -> None:
        async with Client(srv) as client:
            rec = await client.call_tool("record", {"content": "ref body", "references": [{"path": "src/a.py"}]})
            mid = rec.structured_content["memory_id"]
            rev1 = rec.structured_content["revision_id"]
            assert verifier.tree_calls == 1

            assert (await client.call_tool("get", {"memory_id": mid})).structured_content["staleness"] == "current"

            # Revising content without references skips tree verification
            rev = await client.call_tool("revise", {"memory_id": mid, "expected_revision_id": rev1, "content": "v2"})
            assert not rev.is_error
            assert verifier.tree_calls == 1

            verifier.head_result = (OID2, {"src/a.py": TreeEntry("100644", "blob", BLOB2, "src/a.py")})
            assert (await client.call_tool("get", {"memory_id": mid})).structured_content["staleness"] == "stale"

            verifier.head_result = (OID2, {"src/a.py": None})
            assert (await client.call_tool("get", {"memory_id": mid})).structured_content["staleness"] == "missing"

            verifier.head_result = None
            assert (await client.call_tool("get", {"memory_id": mid})).structured_content["staleness"] == "unchecked"

    anyio.run(scenario)


def test_instructions_and_tool_descriptions_meet_50_percent_budget(tmp_path: Path) -> None:
    svc = MemoryService(SQLiteRepository(tmp_path / "m.sqlite3"), Scope("budget", "local"))
    srv = create_server(svc)

    async def check() -> None:
        async with Client(srv) as client:
            tools = (await client.list_tools()).tools
            resources = (await client.list_resources()).resources
            tool_names = {tool.name for tool in tools}
            assert {"status", "spaces"} <= tool_names
            assert resources == []
            tool_desc_chars = sum(len(tool.description or "") for tool in tools)
            assert len(INSTRUCTIONS) + tool_desc_chars <= BASELINE_AUTONOMOUS_BUDGET // 2
            assert len(_EXPLICIT.text or "") + tool_desc_chars <= BASELINE_EXPLICIT_BUDGET // 2

    anyio.run(check)


def _has_title_metadata(node: Any) -> bool:
    if isinstance(node, list):
        return any(_has_title_metadata(item) for item in node)
    if not isinstance(node, dict):
        return False
    for key, val in node.items():
        if key == "title" and isinstance(val, str):
            return True
        if _has_title_metadata(val):
            return True
    return False


def test_mcp_tool_schemas_strip_titles_and_respect_size_budget(tmp_path: Path) -> None:
    svc = MemoryService(SQLiteRepository(tmp_path / "m.sqlite3"), Scope("compact", "local"))
    srv = create_server(svc)

    async def check() -> None:
        async with Client(srv) as client:
            tools = (await client.list_tools()).tools
            assert len(tools) == 9
            input_chars = 0
            for tool in tools:
                assert not _has_title_metadata(tool.input_schema), f"title left in {tool.name}.input_schema"
                if tool.output_schema is not None:
                    assert not _has_title_metadata(tool.output_schema), f"title left in {tool.name}.output_schema"
                input_chars += len(json.dumps(tool.input_schema))
            assert input_chars <= 6500, f"compacted input_schema total too large: {input_chars}"

    anyio.run(check)


def test_lean_tool_profile_exposes_core_four_tools_and_works_end_to_end(tmp_path: Path) -> None:
    svc = MemoryService(SQLiteRepository(tmp_path / "m.sqlite3"), Scope("lean", "local"))
    srv = create_server(svc, tool_profile="lean")

    async def check() -> None:
        async with Client(srv) as client:
            tools = (await client.list_tools()).tools
            assert {tool.name for tool in tools} == {"search", "get", "record", "revise"}
            assert all(tool.output_schema is None for tool in tools)
            wire_total = sum(len(json.dumps(tool.model_dump())) for tool in tools)
            assert wire_total <= 7500, f"lean wire schema too large: {wire_total}"

            rec = await client.call_tool("record", {"content": "lean profile fact", "tags": ["lean"]})
            assert not rec.is_error
            mid = rec.structured_content["memory_id"]
            rev1 = rec.structured_content["revision_id"]

            hits = await client.call_tool("search", {"query": "lean profile"})
            assert not hits.is_error
            assert [h["memory_id"] for h in hits.structured_content["hits"]] == [mid]

            got = await client.call_tool("get", {"memory_id": mid})
            assert not got.is_error
            assert got.structured_content["content"] == "lean profile fact"

            patched = await client.call_tool(
                "revise",
                {"memory_id": mid, "expected_revision_id": rev1, "content": "lean profile v2"},
            )
            assert not patched.is_error
            got2 = await client.call_tool("get", {"memory_id": mid})
            assert got2.structured_content["content"] == "lean profile v2"
            assert got2.structured_content["tags"] == ["lean"]

    anyio.run(check)
