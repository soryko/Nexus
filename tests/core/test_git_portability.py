"""Tests for git portability (--no-lazy-fetch detection, partial clones) and batched HEAD checks."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest
from test_repository_identity import SCOPE, git, init_repo

from nexus_memory.domain.errors import VerificationUnavailable
from nexus_memory.domain.models import HeadComparison, MemoryInput, ReferenceInput
from nexus_memory.git import GitCli, bind_repository
from nexus_memory.memory import MemoryService
from nexus_memory.storage import SQLiteRepository

REAL_GIT = shutil.which("git") or "git"


def _make_git_wrapper(
    directory: Path,
    *,
    reject_lazy_fetch: bool = False,
    version: str = "2.43.0",
    log_file: Path | None = None,
    sleep_on_subcommand: tuple[str, float] | None = None,
    fail_subcommand: tuple[str, int] | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    wrapper = directory / "git"
    log_repr = repr(str(log_file)) if log_file is not None else "None"
    sleep_repr = repr(sleep_on_subcommand)
    fail_repr = repr(fail_subcommand)
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        f"REAL_GIT = {REAL_GIT!r}\n"
        f"REJECT_LAZY = {reject_lazy_fetch!r}\n"
        f"VERSION = {version!r}\n"
        f"LOG_FILE = {log_repr}\n"
        f"SLEEP_CFG = {sleep_repr}\n"
        f"FAIL_CFG = {fail_repr}\n"
        "args = sys.argv[1:]\n"
        "if LOG_FILE is not None:\n"
        "    with open(LOG_FILE, 'a', encoding='utf-8') as f:\n"
        "        f.write(json.dumps(args) + '\\n')\n"
        "if REJECT_LAZY and '--no-lazy-fetch' in args:\n"
        "    sys.stderr.write(\"error: unknown option `no-lazy-fetch'\\n\")\n"
        "    sys.exit(129)\n"
        "if args == ['--version'] or args == ['--no-lazy-fetch', '--version']:\n"
        "    sys.stdout.write(f'git version {VERSION}\\n')\n"
        "    sys.exit(0)\n"
        "if SLEEP_CFG is not None and SLEEP_CFG[0] in args:\n"
        "    time.sleep(SLEEP_CFG[1])\n"
        "if FAIL_CFG is not None and FAIL_CFG[0] in args:\n"
        "    sys.exit(FAIL_CFG[1])\n"
        "os.execv(REAL_GIT, [REAL_GIT, *args])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    return wrapper


def _read_invocations(log_file: Path) -> list[list[str]]:
    import json

    if not log_file.exists():
        return []
    return [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines() if line]


def _service(db: Path, checkout: Path, cli: GitCli) -> MemoryService:
    store = SQLiteRepository(db)
    binding, verifier = bind_repository(store, SCOPE, checkout, None, cli)
    return MemoryService(store, SCOPE, binding, verifier)


class TestGitCliCapabilityDetection:
    def test_probes_once_per_instance_and_keeps_controls(self, tmp_path: Path) -> None:
        log = tmp_path / "calls.jsonl"
        wrapper = _make_git_wrapper(tmp_path / "bin", reject_lazy_fetch=False, version="2.54.0", log_file=log)
        cli = GitCli(str(wrapper))
        repo = init_repo(tmp_path / "repo")

        assert cli.supports_lazy_fetch() is True
        assert cli.git_version() == "2.54.0"
        assert cli.supports_lazy_fetch() is True
        assert GitCli.CONTROLS == ("--no-replace-objects", "--no-lazy-fetch", "--literal-pathspecs")

        info = cli.inspect(repo)
        assert info.object_format in {"sha1", "sha256"}

        invocations = _read_invocations(log)
        probe_calls = [args for args in invocations if "--version" in args]
        assert probe_calls == [["--no-lazy-fetch", "--version"]]

    def test_legacy_git_without_lazy_fetch_verifies_normal_clone(self, tmp_path: Path) -> None:
        log = tmp_path / "calls.jsonl"
        wrapper = _make_git_wrapper(tmp_path / "bin", reject_lazy_fetch=True, version="2.43.0", log_file=log)
        cli = GitCli(str(wrapper))
        repo = init_repo(tmp_path / "repo")

        assert cli.supports_lazy_fetch() is False
        assert cli.git_version() == "2.43.0"
        assert GitCli.CONTROLS == ("--no-replace-objects", "--no-lazy-fetch", "--literal-pathspecs")

        svc = _service(tmp_path / "mem.sqlite3", repo, cli)
        assert svc.verifier is not None
        head = svc.verifier.resolve_commit("HEAD")
        assert head == git(repo, "rev-parse", "HEAD")
        entries = svc.verifier.tree_entries(head, "file.txt")
        assert len(entries) == 1 and entries[0].path == "file.txt"

        receipt = svc.record(MemoryInput("verified on 2.43", references=(ReferenceInput("file.txt"),)), "k1")
        assert svc.compare_at_head(receipt.memory_id, receipt.revision_id, 0) == HeadComparison(
            "Matches at HEAD", head, head,
        )

        # Every non-probe git command must omit --no-lazy-fetch while keeping the other controls.
        non_probe = [args for args in _read_invocations(log) if "--version" not in args]
        assert non_probe
        for args in non_probe:
            assert "--no-lazy-fetch" not in args
            assert "--no-replace-objects" in args
            assert "--literal-pathspecs" in args

    def test_apple_git_version_parsing_and_missing_binary(self, tmp_path: Path) -> None:
        wrapper = _make_git_wrapper(
            tmp_path / "bin",
            reject_lazy_fetch=True,
            version="2.39.5 (Apple Git-154)",
        )
        cli = GitCli(str(wrapper))
        assert cli.supports_lazy_fetch() is False
        assert cli.git_version() == "2.39.5"

        missing = GitCli(str(tmp_path / "does-not-exist"))
        assert missing.supports_lazy_fetch() is False
        assert missing.git_version() is None

    def test_legacy_git_rejects_partial_clone_with_extensions_partialclone(self, tmp_path: Path) -> None:
        repo = init_repo(tmp_path / "repo")
        git(repo, "config", "extensions.partialclone", "origin")

        legacy = GitCli(str(_make_git_wrapper(tmp_path / "bin", reject_lazy_fetch=True, version="2.43.0")))
        with pytest.raises(VerificationUnavailable, match="git >= 2.44 is required to verify partial clones"):
            legacy.inspect(repo)

        # Already-registered repository degrades to verifier=None and fails closed on verifying writes.
        db = tmp_path / "mem.sqlite3"
        modern = GitCli(str(_make_git_wrapper(tmp_path / "modern", reject_lazy_fetch=False, version="2.54.0")))
        _service(db, repo, modern)

        degraded = _service(db, repo, legacy)
        assert degraded.binding is not None
        assert degraded.verifier is None
        with pytest.raises(VerificationUnavailable):
            degraded.record(MemoryInput("ref", references=(ReferenceInput("file.txt"),)), "k1")

    def test_legacy_git_rejects_partial_clone_with_remote_promisor(self, tmp_path: Path) -> None:
        repo = init_repo(tmp_path / "repo")
        git(repo, "config", "remote.origin.promisor", "true")

        legacy = GitCli(str(_make_git_wrapper(tmp_path / "bin", reject_lazy_fetch=True, version="2.43.0")))
        with pytest.raises(VerificationUnavailable, match="git >= 2.44 is required to verify partial clones"):
            legacy.inspect(repo)

    def test_modern_git_allows_partial_clone(self, tmp_path: Path) -> None:
        repo = init_repo(tmp_path / "repo")
        git(repo, "config", "core.repositoryformatversion", "1")
        git(repo, "config", "extensions.partialclone", "origin")
        git(repo, "config", "remote.origin.promisor", "true")

        modern = GitCli()
        assert modern.supports_lazy_fetch() is True
        info = modern.inspect(repo)
        assert info.object_format == "sha1"


class TestBatchedCheckPathsAtHead:
    def test_matching_changed_missing_and_dedup(self, tmp_path: Path) -> None:
        repo = init_repo(tmp_path / "repo")
        svc = _service(tmp_path / "mem.sqlite3", repo, GitCli())
        verifier = svc.verifier
        assert verifier is not None

        head1 = git(repo, "rev-parse", "HEAD")
        blob_file = git(repo, "hash-object", "--", "file.txt")
        blob_sub = git(repo, "hash-object", "--", "sub/file.txt")

        res = verifier.check_paths_at_head(["file.txt", "sub/file.txt", "file.txt", "missing.txt", "../bad"])
        assert res is not None
        oid, entries = res
        assert oid == head1
        assert list(entries.keys()) == ["file.txt", "sub/file.txt", "missing.txt"]
        assert entries["file.txt"] is not None and entries["file.txt"].object_oid == blob_file
        assert entries["sub/file.txt"] is not None and entries["sub/file.txt"].object_oid == blob_sub
        assert entries["missing.txt"] is None

        # Modify file.txt and delete sub/file.txt in new commits.
        (repo / "file.txt").write_text("updated content\n", encoding="utf-8")
        git(repo, "commit", "-qam", "update file")
        git(repo, "rm", "-q", "sub/file.txt")
        git(repo, "commit", "-qm", "remove sub file")
        head2 = git(repo, "rev-parse", "HEAD")
        new_blob_file = git(repo, "hash-object", "--", "file.txt")

        res2 = verifier.check_paths_at_head(["file.txt", "sub/file.txt"])
        assert res2 is not None
        oid2, entries2 = res2
        assert oid2 == head2
        assert entries2["file.txt"] is not None and entries2["file.txt"].object_oid == new_blob_file
        assert entries2["file.txt"].object_oid != blob_file
        assert entries2["sub/file.txt"] is None

    def test_empty_or_invalid_only_returns_none(self, tmp_path: Path) -> None:
        repo = init_repo(tmp_path / "repo")
        svc = _service(tmp_path / "mem.sqlite3", repo, GitCli())
        assert svc.verifier is not None
        assert svc.verifier.check_paths_at_head([]) is None
        assert svc.verifier.check_paths_at_head(["../escape", "/abs/path", "a\x00b"]) is None

    def test_head_cache_hit_and_invalidation(self, tmp_path: Path) -> None:
        log = tmp_path / "calls.jsonl"
        wrapper = _make_git_wrapper(tmp_path / "bin", reject_lazy_fetch=False, version="2.54.0", log_file=log)
        repo = init_repo(tmp_path / "repo")
        svc = _service(tmp_path / "mem.sqlite3", repo, GitCli(str(wrapper)))
        verifier = svc.verifier
        assert verifier is not None

        # Clear setup calls from bind_repository.
        log.write_text("", encoding="utf-8")

        # 1. Cold call: spawns rev-parse + ls-tree.
        res1 = verifier.check_paths_at_head(["file.txt"])
        assert res1 is not None
        calls1 = _read_invocations(log)
        assert [c[3] for c in calls1] == ["rev-parse", "ls-tree"]

        # 2. Warm call with unchanged HEAD: spawns ONLY ls-tree (no rev-parse).
        log.write_text("", encoding="utf-8")
        res2 = verifier.check_paths_at_head(["sub/file.txt"])
        assert res2 is not None and res2[0] == res1[0]
        calls2 = _read_invocations(log)
        assert [c[3] for c in calls2] == ["ls-tree"]

        # 3. Commit moves branch ref: cache invalidates, spawns rev-parse + ls-tree.
        (repo / "file.txt").write_text("v2\n", encoding="utf-8")
        git(repo, "commit", "-qam", "v2")
        head2 = git(repo, "rev-parse", "HEAD")

        log.write_text("", encoding="utf-8")
        res3 = verifier.check_paths_at_head(["file.txt"])
        assert res3 is not None and res3[0] == head2
        calls3 = _read_invocations(log)
        assert [c[3] for c in calls3] == ["rev-parse", "ls-tree"]

        # 4. Detach HEAD: cache invalidates again, then warms on detached HEAD.
        git(repo, "checkout", "-q", "--detach", res1[0])
        log.write_text("", encoding="utf-8")
        res4 = verifier.check_paths_at_head(["file.txt"])
        assert res4 is not None and res4[0] == res1[0]
        assert [c[3] for c in _read_invocations(log)] == ["rev-parse", "ls-tree"]

        log.write_text("", encoding="utf-8")
        res5 = verifier.check_paths_at_head(["file.txt"])
        assert res5 is not None and res5[0] == res1[0]
        assert [c[3] for c in _read_invocations(log)] == ["ls-tree"]

    def test_linked_worktree_and_packed_refs_cache_invalidation(self, tmp_path: Path) -> None:
        repo = init_repo(tmp_path / "repo")
        linked = tmp_path / "linked"
        git(repo, "worktree", "add", "-q", str(linked), "-b", "topic")

        svc = _service(tmp_path / "mem.sqlite3", linked, GitCli())
        verifier = svc.verifier
        assert verifier is not None

        head_before = git(linked, "rev-parse", "HEAD")
        res1 = verifier.check_paths_at_head(["file.txt"])
        assert res1 is not None and res1[0] == head_before

        # Pack refs so loose ref disappears, then commit on linked worktree.
        git(linked, "pack-refs", "--all")
        res_packed = verifier.check_paths_at_head(["file.txt"])
        assert res_packed is not None and res_packed[0] == head_before

        (linked / "file.txt").write_text("topic change\n", encoding="utf-8")
        git(linked, "commit", "-qam", "topic commit")
        head_after = git(linked, "rev-parse", "HEAD")
        assert head_after != head_before

        res_after = verifier.check_paths_at_head(["file.txt"])
        assert res_after is not None and res_after[0] == head_after

    def test_timeout_and_errors_fail_open_returning_none(self, tmp_path: Path) -> None:
        repo = init_repo(tmp_path / "repo")
        db = tmp_path / "mem.sqlite3"
        # Bind cleanly first, then swap in a slow wrapper on verifier.git.
        svc = _service(db, repo, GitCli())
        verifier = svc.verifier
        assert verifier is not None

        slow = _make_git_wrapper(
            tmp_path / "slow",
            reject_lazy_fetch=False,
            version="2.54.0",
            sleep_on_subcommand=("ls-tree", 0.5),
        )
        verifier.git = GitCli(str(slow))
        assert verifier.check_paths_at_head(["file.txt"], timeout=0.05) is None
        assert verifier.check_paths_at_head(["file.txt"], timeout=0.0) is None

        # Non-zero ls-tree exit fails open.
        failing = _make_git_wrapper(
            tmp_path / "fail",
            reject_lazy_fetch=False,
            version="2.54.0",
            fail_subcommand=("ls-tree", 128),
        )
        verifier.git = GitCli(str(failing))
        assert verifier.check_paths_at_head(["file.txt"]) is None

        # Unusable binary fails open.
        verifier.git = GitCli(str(tmp_path / "missing-git"))
        assert verifier.check_paths_at_head(["file.txt"]) is None

        # Unborn HEAD fails open.
        git(repo, "checkout", "--orphan", "unborn")
        verifier.git = GitCli()
        assert verifier.check_paths_at_head(["file.txt"]) is None
