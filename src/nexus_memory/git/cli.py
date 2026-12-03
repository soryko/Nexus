from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time

from nexus_memory.domain.errors import (
    CommitNotFound,
    InvalidReference,
    RepositoryMismatch,
    RepositoryUnbound,
    VerificationUnavailable,
)
from nexus_memory.domain.models import HEX, OBJECT_FORMATS, TreeEntry, validate_reference_path

from .token import read_token

# Environment variables that would redirect git away from the checkout named at launch.
# Removing them keeps the binding a property of the path, not of whoever launched us.
_REDIRECTING = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
)
_VERSION_RE = re.compile(r"git\s+version\s+([0-9]+(?:\.[0-9]+)*[^\s]*)", re.IGNORECASE)


def _lstat_token(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = os.lstat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


def _stat_token(path: Path) -> tuple[int, int, int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)


@dataclass(frozen=True, slots=True)
class CheckoutInfo:
    common_dir: Path        # canonical: --path-format=absolute, then realpath
    object_format: str      # "sha1" or "sha256"


class GitCli:
    """The only code that spawns ``git`` or reads its output.

    Every invocation carries ``--no-replace-objects --literal-pathspecs``, plus
    ``--no-lazy-fetch`` when supported by the installed git (>= 2.44), and runs with
    ``GIT_TERMINAL_PROMPT=0``. These are guarantees, not hygiene: a replacement ref
    substitutes a tree silently, a partial clone fetches on read, and pathspec magic
    turns caller text into a pattern. stderr is captured and never surfaced, because
    git's messages disclose the checkout location.
    """

    CONTROLS = ("--no-replace-objects", "--no-lazy-fetch", "--literal-pathspecs")

    def __init__(self, executable: str = "git", timeout: float = 30.0) -> None:
        self.executable = executable
        self.timeout = timeout
        self._probe_lock = threading.Lock()
        self._probed = False
        self._lazy_fetch_supported = False
        self._git_version: str | None = None

    @staticmethod
    def available(executable: str = "git") -> bool:
        return shutil.which(executable) is not None

    @staticmethod
    def _parse_version(raw: bytes) -> str | None:
        text = raw.decode("utf-8", "replace").strip()
        match = _VERSION_RE.search(text)
        return match.group(1) if match else None

    def _environment(self) -> dict[str, str]:
        environment = {key: value for key, value in os.environ.items() if key not in _REDIRECTING}
        environment["GIT_TERMINAL_PROMPT"] = "0"
        return environment

    def _probe(self, timeout: float | None = None) -> None:
        """Probe ``--no-lazy-fetch`` support and git version once per instance."""
        if self._probed:
            return
        with self._probe_lock:
            if self._probed:
                return
            probe_timeout = self.timeout if timeout is None else min(self.timeout, timeout)
            if probe_timeout <= 0:
                if timeout is None or probe_timeout >= self.timeout:
                    self._lazy_fetch_supported = False
                    self._git_version = None
                    self._probed = True
                return
            env = self._environment()
            try:
                probe = subprocess.run(
                    [self.executable, "--no-lazy-fetch", "--version"],
                    env=env,
                    capture_output=True,
                    timeout=probe_timeout,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
            except OSError:
                self._lazy_fetch_supported = False
                self._git_version = None
                self._probed = True
                return
            except subprocess.TimeoutExpired:
                if timeout is None or probe_timeout >= self.timeout:
                    self._lazy_fetch_supported = False
                    self._git_version = None
                    self._probed = True
                return
            if probe.returncode == 0:
                self._lazy_fetch_supported = True
                self._git_version = self._parse_version(probe.stdout)
                self._probed = True
                return
            self._lazy_fetch_supported = False
            try:
                ver = subprocess.run(
                    [self.executable, "--version"],
                    env=env,
                    capture_output=True,
                    timeout=probe_timeout,
                    check=False,
                    stdin=subprocess.DEVNULL,
                )
            except (OSError, subprocess.TimeoutExpired):
                self._git_version = None
            else:
                self._git_version = self._parse_version(ver.stdout) if ver.returncode == 0 else None
            self._probed = True

    def supports_lazy_fetch(self) -> bool:
        self._probe()
        return self._lazy_fetch_supported

    def git_version(self) -> str | None:
        self._probe()
        return self._git_version

    def _controls(self, timeout: float | None = None) -> tuple[str, ...]:
        self._probe(timeout=timeout)
        if self._lazy_fetch_supported:
            return self.CONTROLS
        return tuple(flag for flag in self.CONTROLS if flag != "--no-lazy-fetch")

    def _exec(self, cwd: Path, timeout: float, *arguments: str) -> subprocess.CompletedProcess[bytes]:
        if timeout <= 0:
            raise VerificationUnavailable("git did not answer in time")
        command = [self.executable, *self._controls(timeout=timeout), *arguments]
        try:
            return subprocess.run(
                command, cwd=str(cwd), env=self._environment(), capture_output=True,
                timeout=timeout, check=False, stdin=subprocess.DEVNULL,
            )
        except OSError as error:
            # Every way the spawn itself can fail, not the three that were named: an
            # executable of the wrong binary format raises a bare OSError (ENOEXEC), which
            # escaped to the CLI's own OSError handler and was reported as a database that
            # could not be opened. A git that cannot be launched is one that cannot answer.
            raise VerificationUnavailable("git is unavailable") from error
        except subprocess.TimeoutExpired as error:
            raise VerificationUnavailable("git did not answer in time") from error

    def _run(self, cwd: Path, *arguments: str) -> subprocess.CompletedProcess[bytes]:
        return self._exec(cwd, self.timeout, *arguments)

    def _is_partial_clone(self, checkout: Path) -> bool:
        ext = self._run(checkout, "config", "--get", "extensions.partialclone")
        if ext.returncode == 0 and ext.stdout.strip():
            return True
        promisor = self._run(checkout, "config", "--get-regexp", r"^remote\..*\.promisor$")
        if promisor.returncode == 0:
            for line in promisor.stdout.decode("utf-8", "surrogateescape").splitlines():
                parts = line.strip().split(None, 1)
                if not parts:
                    continue
                if len(parts) == 1 or parts[1].strip().lower() not in {"false", "0", "no", "off", ""}:
                    return True
        return False

    def read_blob(self, object_oid: str, *, max_bytes: int, checkout: Path | None = None) -> bytes:
        """Read only an immutable, full-OID blob. Reject by size before reading bytes."""
        from nexus_memory.domain.errors import InvalidEvidence
        if (len(object_oid) not in (40, 64) or not HEX.fullmatch(object_oid)
                or type(max_bytes) is not int or not 0 <= max_bytes <= 1 << 20):
            raise InvalidEvidence('invalid blob request')
        cwd = checkout or Path.cwd()
        kind = self._run(cwd, 'cat-file', '-t', object_oid)
        size = self._run(cwd, 'cat-file', '-s', object_oid)
        if (kind.returncode or kind.stdout != b'blob\n' or size.returncode
                or not size.stdout.strip().isdigit() or int(size.stdout) > max_bytes):
            raise InvalidEvidence('blob unavailable or too large')
        result = self._run(cwd, 'cat-file', 'blob', object_oid)
        if result.returncode or len(result.stdout) != int(size.stdout):
            raise InvalidEvidence('blob unavailable')
        return result.stdout

    def inspect(self, checkout: Path) -> CheckoutInfo:
        """Locate the shared Git directory and read the object format, for binding."""
        if not checkout.is_dir():
            raise RepositoryUnbound("the repository path is not a directory")
        result = self._run(checkout, "rev-parse", "--path-format=absolute", "--git-common-dir", "--show-object-format")
        if result.returncode != 0:
            raise RepositoryUnbound("the repository path is not a git checkout")
        lines = result.stdout.decode("utf-8", "surrogateescape").splitlines()
        if len(lines) != 2 or lines[1] not in OBJECT_FORMATS:
            raise RepositoryUnbound("the repository could not be inspected")
        if not self.supports_lazy_fetch() and self._is_partial_clone(checkout):
            raise VerificationUnavailable("git >= 2.44 is required to verify partial clones")
        return CheckoutInfo(Path(lines[0]).resolve(), lines[1])


class GitCliVerifier:
    """Resolve a commit spec once; read one tree entry per path against the resolved commit.

    Acceptance of an entry (one record, byte-equal name, blob, supported mode) is decided
    by the service, not here: this class returns what git returned.
    """

    # --full-tree fixes the coordinate system at the repository root whatever the process
    # working directory is; -z delivers pathnames unquoted, one record per NUL.
    LS_TREE_FLAGS = ("--full-tree", "-z")

    def __init__(self, git: GitCli, checkout: Path, object_format: str,
                 common_dir: Path, token: str) -> None:
        self.git = git
        self.checkout = checkout
        self.object_format = object_format
        self.width = OBJECT_FORMATS[object_format]
        self.common_dir = common_dir
        self.token = token
        self._head_cache: tuple[tuple[object, ...], str] | None = None

    def _locate_git_dir(self) -> Path:
        try:
            current = self.checkout.resolve()
            device = current.stat().st_dev
        except OSError:
            return self.common_dir
        for directory in (current, *current.parents):
            try:
                if directory.stat().st_dev != device:
                    break
                dot_git = directory / ".git"
                if dot_git.is_dir():
                    return dot_git.resolve()
                if dot_git.is_file():
                    line = dot_git.read_text("utf-8").strip()
                    if line.startswith("gitdir:"):
                        return (directory / line[len("gitdir:"):].strip()).resolve()
                    break
            except (OSError, ValueError):
                break
        return self.common_dir

    def _head_cache_key(self) -> tuple[object, ...] | None:
        git_dir = self._locate_git_dir()
        head_file = git_dir / "HEAD"
        head_stat = _lstat_token(head_file)
        if head_stat is None:
            return None
        try:
            if head_file.is_symlink():
                target = os.readlink(head_file)
                ref_name: str | None = target if target.startswith("refs/") else None
            else:
                with head_file.open("rb") as handle:
                    raw = handle.read(512)
                if raw.startswith(b"ref:"):
                    ref_name = raw[4:].decode("utf-8", "strict").strip()
                else:
                    ref_name = None
        except (OSError, UnicodeDecodeError):
            return None
        if ref_name is not None:
            if not ref_name.startswith("refs/") or ref_name.startswith("/") or ".." in ref_name.split("/"):
                return None
            ref_path = self.common_dir / ref_name
            if git_dir != self.common_dir and (git_dir / ref_name).exists():
                ref_path = git_dir / ref_name
            return (
                str(head_file),
                head_stat,
                str(ref_path),
                _stat_token(ref_path),
                _stat_token(self.common_dir / "packed-refs"),
            )
        return (str(head_file), head_stat, None, None, None)

    def check_paths_at_head(
        self,
        paths: Sequence[str],
        *,
        timeout: float = 0.15,
    ) -> tuple[str, dict[str, TreeEntry | None]] | None:
        """Advisory batched HEAD lookup for recall/get staleness badges; fails open to ``None``."""
        unique_paths: list[str] = []
        seen: set[str] = set()
        for raw in paths:
            try:
                valid = validate_reference_path(raw)
            except InvalidReference:
                continue
            if valid not in seen:
                seen.add(valid)
                unique_paths.append(valid)
        if not unique_paths:
            return None
        if timeout <= 0 or self.git.timeout <= 0:
            return None

        deadline = time.monotonic() + min(timeout, self.git.timeout)
        try:
            cache_key = self._head_cache_key()
            head_oid: str | None = None
            cached = self._head_cache
            if cache_key is not None and cached is not None and cached[0] == cache_key:
                head_oid = cached[1]
            if head_oid is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                rev = self.git._exec(
                    self.checkout, left,
                    "rev-parse", "--verify", "--quiet", "--end-of-options", "HEAD^{commit}",
                )
                if rev.returncode != 0:
                    return None
                candidate = rev.stdout.decode("ascii", "replace").strip()
                if not HEX.fullmatch(candidate) or len(candidate) != self.width:
                    return None
                head_oid = candidate
                if cache_key is not None:
                    self._head_cache = (cache_key, head_oid)

            left = deadline - time.monotonic()
            if left <= 0:
                return None
            result = self.git._exec(
                self.checkout, left,
                "ls-tree", *self.LS_TREE_FLAGS, head_oid, "--", *unique_paths,
            )
            if result.returncode != 0:
                return None
            entries: dict[str, TreeEntry | None] = {path: None for path in unique_paths}
            for record in result.stdout.split(b"\0"):
                if not record:
                    continue
                header, name = record.split(b"\t", 1)
                mode, entry_type, oid = header.decode("ascii").split(" ")
                record_path = name.decode("utf-8", "surrogateescape")
                if record_path in entries:
                    entries[record_path] = TreeEntry(mode, entry_type, oid, record_path)
            return head_oid, entries
        except (VerificationUnavailable, OSError, subprocess.SubprocessError, ValueError, UnicodeDecodeError):
            return None

    def check_identity(self) -> None:
        """Confirm the bound checkout path still hosts the repository bound at launch.

        The binding is established once and the pathname is followed on every later
        invocation, so a checkout that is moved away and replaced would otherwise have the
        replacement's commits resolved here and stamped with the departed repository's
        identity. The token decides that question, because the token is the registration.
        The common directory is only a locator — it is reused by whatever is put at that
        path next, and it changes when a repository moves while staying the same
        repository — so it is re-read to find the token and then updated, never compared.
        Comparing it refused a repository that had merely been relocated, which is the one
        case this is documented not to refuse. A ``rev-parse`` at each end of a verifying
        write is the price of the recorded ``repository_id`` being true when the evidence
        was taken.

        A checkout that merely moved with its Git directory still matches: this refuses a
        changed binding, not a changed path.

        The confirmation holds for one instant. Commands issued afterwards resolve the
        bound pathname again, so a caller that writes what they return brackets the window
        with a second call rather than trusting a single one; see ``MemoryService._verify``.
        """
        try:
            info = self.git.inspect(self.checkout)
        except RepositoryUnbound as error:
            raise RepositoryMismatch("the bound checkout is no longer a git checkout") from error
        if info.object_format != self.object_format:
            raise RepositoryMismatch("the bound checkout now resolves to a different repository")
        if read_token(info.common_dir) != self.token:
            raise RepositoryMismatch("the bound checkout now resolves to a different repository")
        self.common_dir = info.common_dir

    def resolve_commit(self, spec: str) -> str | None:
        """Typed resolution: an annotated tag dereferences to its commit, a tree is refused."""
        result = self.git._run(self.checkout, "rev-parse", "--verify", "--quiet", "--end-of-options", f"{spec}^{{commit}}")
        if result.returncode != 0:
            return None
        oid = result.stdout.decode("ascii", "replace").strip()
        if not HEX.fullmatch(oid):
            raise CommitNotFound("commit could not be resolved")
        return oid

    def check_entry_object(self, entry: TreeEntry) -> None:
        """ls-tree can list a missing blob. Inspect its header, never its body."""
        if not HEX.fullmatch(entry.object_oid) or len(entry.object_oid) != self.width:
            raise InvalidReference("invalid tree entry object id")
        if entry.mode == "160000" and entry.entry_type == "commit":
            return  # A gitlink names another repository's commit; do not follow it.
        result = self.git._run(self.checkout, "cat-file", "-t", entry.object_oid)
        if result.returncode or result.stdout.strip() != entry.entry_type.encode("ascii"):
            raise VerificationUnavailable("tree entry object is unavailable")

    def tree_entries(self, commit_oid: str, path: str) -> tuple[TreeEntry, ...]:
        """Raw ``ls-tree --full-tree -z`` records for a pathspec against a fixed commit.

        Absence is empty output with exit 0, never a non-zero exit; a non-zero exit after a
        successful resolution is a pathspec git would not take, which validation should
        already have refused.
        """
        result = self.git._run(self.checkout, "ls-tree", *self.LS_TREE_FLAGS, commit_oid, "--", path)
        if result.returncode != 0:
            raise InvalidReference("reference could not be checked against the commit")
        entries = []
        for record in result.stdout.split(b"\0"):
            if not record:
                continue
            try:
                header, name = record.split(b"\t", 1)
                mode, entry_type, oid = header.decode("ascii").split(" ")
            except (ValueError, UnicodeDecodeError) as error:
                raise InvalidReference("reference could not be checked against the commit") from error
            entries.append(TreeEntry(mode, entry_type, oid, name.decode("utf-8", "surrogateescape")))
        return tuple(entries)
