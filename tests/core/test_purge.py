"""Tests for physical purge across SQLiteRepository, MemoryService, and launcher CLI."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from nexus_memory import launcher
from nexus_memory.domain.errors import InvalidInput, MemoryNotFound
from nexus_memory.domain.models import MemoryInput, ReferenceInput, Scope, SearchQuery
from nexus_memory.git import GitCli, bind_repository
from nexus_memory.memory import MemoryService
from nexus_memory.storage import SQLiteRepository


def _raw_db_bytes(db_path: Path) -> bytes:
    buf = bytearray()
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(f"{db_path}{suffix}")
        if candidate.exists():
            buf.extend(candidate.read_bytes())
    return bytes(buf)


def _init_repo(path: Path) -> Path:
    subprocess.run(["git", "init", "-q", str(path)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.email", "test@example.invalid"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "config", "user.name", "Test"], check=True, capture_output=True)
    (path / "tracked.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(path), "add", "tracked.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "init"], check=True, capture_output=True)
    return path


@pytest.mark.parametrize("index_profile", ["exact", "dual", "split"])
@pytest.mark.parametrize("history_profile", ["none", "all"])
def test_purge_removes_all_tables_and_raw_canary_bytes(
    tmp_path: Path,
    index_profile: str,
    history_profile: str,
) -> None:
    db_path = tmp_path / f"mem_{index_profile}_{history_profile}.sqlite3"
    repo_dir = _init_repo(tmp_path / f"repo_{index_profile}_{history_profile}")
    store = SQLiteRepository(db_path, index_profile=index_profile, history_profile=history_profile)
    scope = Scope("purge-ns", "local")
    binding, verifier = bind_repository(store, scope, repo_dir, None, GitCli())
    svc = MemoryService(store, scope, binding, verifier)

    canary_v1 = "CANARY_ERASE_V1_991188"
    canary_v2 = "CANARY_ERASE_V2_772233"
    canary_tag = "canary-tag-6655"
    canary_uri = "https://canary-uri.example.invalid/4433"
    canary_snap = "canary-snapshot-2211"

    r1 = svc.record(
        MemoryInput(
            f"Decision body {canary_v1}",
            kind="decision",
            tags=(canary_tag,),
            source_uri=canary_uri,
            snapshot=canary_snap,
            references=(ReferenceInput("tracked.py"),),
        ),
        "p-1",
    )
    r2 = svc.revise(
        r1.memory_id,
        r1.revision_id,
        MemoryInput(
            f"Revised body {canary_v2}",
            kind="constraint",
            tags=(canary_tag,),
            references=(ReferenceInput("tracked.py"),),
        ),
        "p-2",
    )
    svc.record(MemoryInput("Survivor memory stays intact"), "p-keep")

    svc.forget(r1.memory_id, r2.revision_id, "p-forget")

    # Forgotten content is still present in SQLite before physical purge.
    assert canary_v1.encode() in _raw_db_bytes(db_path)

    report = svc.purge(all_forgotten=True)
    assert report.purged_memories == 1
    assert report.purged_revisions == 2
    assert report.purged_blobs == 2
    assert report.purged_references == 2
    assert report.purged_receipts == 3
    assert report.purged_outbox == 3
    assert report.vacuumed is True

    with pytest.raises(MemoryNotFound):
        svc.get(r1.memory_id)
    assert svc.search(SearchQuery(canary_v2)).hits == ()
    status = svc.status()
    assert status.active_memories == 1
    assert status.forgotten_memories == 0
    assert status.revisions == 1

    raw = _raw_db_bytes(db_path)
    for secret_str in (canary_v1, canary_v2, canary_tag, canary_uri, canary_snap):
        assert secret_str.encode() not in raw


def test_purge_active_memory_preserves_shared_blob_until_last_ref_gone(tmp_path: Path) -> None:
    db_path = tmp_path / "shared.sqlite3"
    store = SQLiteRepository(db_path)
    svc = MemoryService(store, Scope("shared-ns", "local"))
    shared_text = "CANARY_SHARED_BLOB_887766"

    a = svc.record(MemoryInput(shared_text, tags=("alpha",)), "shared-a")
    b = svc.record(MemoryInput(shared_text, tags=("beta",)), "shared-b")

    rep_a = svc.purge(memory_id=a.memory_id)
    assert rep_a.purged_memories == 1
    assert rep_a.purged_blobs == 0
    assert svc.get(b.memory_id).content == shared_text

    rep_b = svc.purge(memory_id=b.memory_id)
    assert rep_b.purged_memories == 1
    assert rep_b.purged_blobs == 1
    assert shared_text.encode() not in _raw_db_bytes(db_path)


def test_purge_validation_and_scope_isolation(tmp_path: Path) -> None:
    db_path = tmp_path / "scopes.sqlite3"
    store = SQLiteRepository(db_path)
    s1 = MemoryService(store, Scope("ns1", "local"))
    s2 = MemoryService(store, Scope("ns2", "local"))

    with pytest.raises(InvalidInput):
        s1.purge()
    with pytest.raises(InvalidInput):
        s1.purge(memory_id="id1", all_forgotten=True)
    with pytest.raises(MemoryNotFound):
        s1.purge(memory_id="missing-id")

    empty_rep = s1.purge(all_forgotten=True)
    assert empty_rep.purged_memories == 0
    assert empty_rep.vacuumed is False

    m1 = s1.record(MemoryInput("CANARY_NS1_ONLY"), "ns1-1")
    m2 = s2.record(MemoryInput("CANARY_NS2_KEEP"), "ns2-1")
    s1.forget(m1.memory_id, m1.revision_id, "ns1-f")
    s2.forget(m2.memory_id, m2.revision_id, "ns2-f")

    rep = s1.purge(all_forgotten=True)
    assert rep.purged_memories == 1
    assert s2.status().forgotten_memories == 1
    assert "CANARY_NS2_KEEP".encode() in _raw_db_bytes(db_path)


def test_launcher_cli_purge_db_and_checkout_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(fake_home))

    # Mode 1: explicit --db and --namespace
    db_path = tmp_path / "direct.sqlite3"
    svc = MemoryService(SQLiteRepository(db_path), Scope("cli-ns", "local"))
    rec = svc.record(MemoryInput("CANARY_CLI_DIRECT_5544"), "cli-1")

    rc = launcher.main(["purge", "--db", str(db_path), "--namespace", "cli-ns", "--memory-id", rec.memory_id, "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["purged_memories"] == 1
    assert payload["vacuumed"] is True
    assert b"CANARY_CLI_DIRECT_5544" not in _raw_db_bytes(db_path)

    # Mode 2: enrolled checkout
    repo_dir = _init_repo(tmp_path / "enrolled-repo")
    assert launcher.main(["enroll", str(repo_dir)]) == 0
    project_id = capsys.readouterr().out.strip()

    from nexus_memory.project_scope import resolve

    project = resolve(repo_dir)
    proj_svc = MemoryService(SQLiteRepository(project.database), Scope(project_id, "local"))
    proj_rec = proj_svc.record(MemoryInput("CANARY_CHECKOUT_PURGE_3322"), "chk-1")
    proj_svc.forget(proj_rec.memory_id, proj_rec.revision_id, "chk-f")

    rc_chk = launcher.main(["purge", str(repo_dir), "--all-forgotten", "--json"])
    assert rc_chk == 0
    chk_payload = json.loads(capsys.readouterr().out)
    assert chk_payload["purged_memories"] == 1
    assert b"CANARY_CHECKOUT_PURGE_3322" not in _raw_db_bytes(project.database)

    # Missing DB / conflicting flags return non-zero
    assert launcher.main(["purge", str(repo_dir), "--db", str(db_path), "--all-forgotten"]) == 2
    assert launcher.main(["purge", "--db", str(tmp_path / "missing.sqlite3"), "--namespace", "x", "--all-forgotten"]) == 1
