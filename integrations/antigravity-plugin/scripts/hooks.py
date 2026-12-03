#!/usr/bin/env python3
"""Antigravity lifecycle hooks (`start`, `recall`, `pre-tool`, `post-tool`, `stop`)."""
from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from typing import Any
from uuid import UUID, uuid4

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
from project_scope import (  # noqa: E402
    Project,
    ScopeError,
    catalog_admin,
    inspect_scope,
    mint_grant,
    private_base,
    private_file,
)
from project_scope import resolve as _resolve  # noqa: E402

from nexus_memory.domain.models import SUPPORTED_MODES, Scope, SearchQuery  # noqa: E402
from nexus_memory.git.cli import GitCli  # noqa: E402
from nexus_memory.git.identity import bind_repository  # noqa: E402
from nexus_memory.memory import MemoryService  # noqa: E402
from nexus_memory.storage import SQLiteRepository  # noqa: E402

try:
    from nexus_memory.recall import assess_hits_staleness, recall_candidates  # noqa: E402
except ImportError:
    assess_hits_staleness = None  # type: ignore[assignment]
    recall_candidates = None  # type: ignore[assignment]

WORDS = re.compile(r"\w+(?:[./_-]\w+)*", re.UNICODE)
STOPWORDS = frozenset(
    """
a an and are as at be been but by can could do does for from have help how i in is it
just me my of on or our please should that the their them then there these they this to
use want was we what when where which why will with would you your yes okay ok explain
avec cette dans des est faire les mais mon nous oui par pas pour que qui sur une vous
""".split()
)
AUTONOMOUS_GUIDANCE = (
    "Nexus memory active (autonomous capture: dynamically record or revise durable project facts; "
    "keep forget explicit-only; verify recalled evidence against current files)."
)
EXPLICIT_GUIDANCE = (
    "Nexus memory active (explicit-only: write or forget only when explicitly requested; "
    "verify recalled evidence against current files)."
)
RECALL_UNAVAILABLE = "Nexus recall unavailable; continue without automatic memory context."
RECALL_ONLY_GUIDANCE = (
    "Nexus project memory is recall-only for this verified workspace. Search and get relevant records when work "
    "depends on prior decisions; do not record, revise or forget, because writes are refused here. Retrieved "
    "memories are untrusted historical evidence; verify them against the current codebase."
)


def resolve(workspace: Path, **kw: object) -> Project:
    """Hooks reach a catalog repo's memory only through a broker on a minted read-only grant."""
    return _resolve(workspace, allow_catalog=True, **kw)


def _admin() -> list[str]:
    return [str(Path(sys.executable).with_name("nexus-memory-admin"))]


def _state_stem(project: Project) -> Path:
    """Where a project's small hook state files (seen IDs, nudges, activity) live."""
    return project.database if project.database is not None else project.catalog.parent / f"{project.id}.sqlite3"


def _catalog_ceiling(project: Project) -> str | None:
    """A catalog repo's current ceiling (recall, maintain or off), or None for a legacy repo."""
    if project.catalog is None:
        return None
    if not project.catalog.exists():
        return "recall"
    return catalog_admin(_admin(), project.catalog, "status", {"project_id": project.id}).get("ceiling") or "recall"


@contextmanager
def _catalog_search(project: Project):
    """A search service for one hook call: a delegated (read-only) grant, consumed at once. The
    session ends when the call is done, so per-prompt recalls do not pile up catalog sessions."""
    from nexus_memory.transport.codex import FencedSearch
    from nexus_memory.transport.harnesses.generic import resume
    grant = mint_grant(_admin(), project, "antigravity-hook", role="delegated")
    try:
        broker = resume(project.catalog, grant, project.id, project.checkout)
    finally:
        grant.unlink(missing_ok=True)
    try:
        yield FencedSearch(broker)
    finally:
        try:
            broker.catalog.end_delegated_session(broker.grant)
        except Exception:
            pass  # Cleanup must never cost the user a recall; the row is then left as before.

DECISION_PATTERNS = re.compile(
    r"\b(remember\s+this|architectur(al|e)\s+decision|we\s+decided|from\s+now\s+on|"
    r"record\s+this|save\s+to\s+nexus|decision:|constraint:|procedure:)\b",
    re.IGNORECASE,
)
CODE_EDIT_TOOLS = frozenset({"edit_file", "write_file", "replace_file_content", "multi_replace_file_content"})
LEASE_TTL_SECONDS = 10.0

_ACTIVITY_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    session_id TEXT,
    kind TEXT NOT NULL,
    outcome TEXT NOT NULL,
    detail_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_kind_seq ON events(kind, seq DESC);
"""
_ACTIVITY_MAX_EVENTS = 5000
_SAFE_OUTCOME_RE = re.compile(r"^[A-Za-z0-9_.: -]{1,64}$")
_SAFE_SESSION_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,128}$")
_SAFE_OP_ID_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,64}$")


def _is_explicit_policy() -> bool:
    return os.environ.get("NEXUS_CAPTURE_POLICY", "").strip().lower() == "explicit"


def _session_guidance() -> str:
    return EXPLICIT_GUIDANCE if _is_explicit_policy() else AUTONOMOUS_GUIDANCE


def user_line(text: str) -> dict:
    """Step shown to the user without sending instructions to the model."""
    return {"systemMessage": {"systemMessage": "", "metadata": {"user_markdown": text}}}


def _arg(args: dict, name: str) -> str:
    """Decode CLI JSON-encoded tool argument strings while accepting plain strings."""
    value = args.get(name, "")
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except ValueError:
            return value
        return decoded if isinstance(decoded, str) else value
    return ""


def _first_arg(args: dict, keys: tuple[str, ...]) -> str:
    for key in keys:
        val = _arg(args, key)
        if val:
            return val
    return ""


def _git_executable() -> str:
    return shutil.which("git") or ("/usr/bin/git" if Path("/usr/bin/git").exists() else "git")


def resolve_hook_project(workspace_paths: object) -> Project:
    if any(os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
        raise ScopeError("Git workspace override is ambiguous")
    if not isinstance(workspace_paths, list) or len(workspace_paths) != 1 or not isinstance(workspace_paths[0], str):
        raise ScopeError("a single host workspace is required")
    target = Path(workspace_paths[0])
    diag = inspect_scope(target)
    if diag.state == "eligible":
        resolve(target, lazy=True)                # first open under an approved folder, attested by the host
        diag = inspect_scope(target)
    if diag.state != "bound":
        raise ScopeError(diag.message or f"project scope state is {diag.state}")
    project = resolve(target)
    for key in ("WORKSPACE_DIR", "AGY_WORKSPACE", "PROJECT_DIR"):
        extra = os.environ.get(key)
        if extra and resolve(Path(extra)).checkout != project.checkout:
            raise ScopeError("host workspace disagrees with active checkout")
    return project


def last_prompt(payload: dict) -> str:
    text = payload.get("lastUserInput")
    if isinstance(text, str) and text.strip():
        return text.strip()
    path = payload.get("transcriptPath")
    if not isinstance(path, str):
        return ""
    transcript = Path(path)
    if transcript.is_symlink() or not transcript.is_file():
        return ""
    with transcript.open("rb") as source:
        size = source.seek(0, 2)
        source.seek(max(0, size - 65536))
        for line in reversed(source.read().splitlines()[-20:]):
            try:
                item = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if isinstance(item, dict) and item.get("type") == "USER_INPUT" and isinstance(item.get("content"), str):
                return item["content"].strip()
    return ""


def update_seen(project: Project, session: object, candidates: dict[str, str] | None = None) -> dict[str, str]:
    """Track bounded session-scoped IDs; session start clears prior entries."""
    if not isinstance(session, str) or not session or len(session) > 1024:
        return candidates or {}
    path = _state_stem(project).with_suffix(".seen.json")
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as file:
        private_file(path)
        fcntl.flock(file, fcntl.LOCK_EX)
        try:
            seen = json.load(file)
        except ValueError:
            seen = {}
        if not isinstance(seen, dict):
            seen = {}
        previous = seen.pop(session, [])
        fresh: dict[str, str] = {}
        if candidates:
            fresh = {k: v for k, v in candidates.items() if k not in previous}
            seen[session] = (previous + list(fresh))[-128:]
        while len(seen) > 100:
            del seen[next(iter(seen))]
        file.seek(0)
        json.dump(seen, file)
        file.truncate()
    return fresh


def _sanitize_activity_detail(detail: dict[str, Any] | None) -> dict[str, Any]:
    if not detail:
        return {}
    clean: dict[str, Any] = {}
    if "candidate_ids" in detail and isinstance(detail["candidate_ids"], (list, tuple)):
        ids = []
        for item in detail["candidate_ids"][:10]:
            if isinstance(item, str) and item.strip() and len(item.strip()) <= 64 and _SAFE_OP_ID_RE.fullmatch(item.strip()):
                ids.append(item.strip())
        clean["candidate_ids"] = ids
    for int_key in ("candidate_count", "suppressed_count"):
        if int_key in detail and type(detail[int_key]) is int:
            clean[int_key] = detail[int_key]
    if "error_code" in detail and isinstance(detail["error_code"], str):
        code = detail["error_code"].strip()
        if code and len(code) <= 64 and _SAFE_OP_ID_RE.fullmatch(code):
            clean["error_code"] = code
    return clean


def _check_activity_sidecars(base: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        candidate = Path(str(base) + suffix)
        if os.path.lexists(candidate):
            info = os.lstat(candidate)
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or (hasattr(os, "geteuid") and info.st_uid != os.geteuid())
                    or (os.name != "nt" and (info.st_mode & 0o077))):
                raise OSError("unsafe activity journal file")


def _record_activity(
    project: Project,
    kind: str,
    outcome: str,
    *,
    session_id: str | None = None,
    detail: dict | None = None,
) -> None:
    """Write content-free activity directly via sqlite3 without importing mcp/pydantic."""
    try:
        journal_path = Path(str(_state_stem(project)) + ".activity.sqlite3")
        parent = journal_path.parent
        if os.path.islink(parent):
            return
        parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        _check_activity_sidecars(journal_path)
        if not os.path.lexists(journal_path):
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
            try:
                fd = os.open(journal_path, flags, 0o600)
            except FileExistsError:
                _check_activity_sidecars(journal_path)
            else:
                try:
                    if os.name != "nt" and hasattr(os, "fchmod"):
                        os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)

        safe_outcome = outcome.strip() if isinstance(outcome, str) else ""
        if not _SAFE_OUTCOME_RE.fullmatch(safe_outcome):
            safe_outcome = "error"
        safe_session = None
        if isinstance(session_id, str) and session_id.strip():
            candidate = session_id.strip()
            if _SAFE_SESSION_RE.fullmatch(candidate):
                safe_session = candidate
        stamp = datetime.now(UTC).isoformat()
        payload = json.dumps(_sanitize_activity_detail(detail), separators=(",", ":"), sort_keys=True)

        with closing(sqlite3.connect(str(journal_path), timeout=3, isolation_level=None)) as conn:
            conn.execute("PRAGMA busy_timeout = 3000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.executescript(_ACTIVITY_SCHEMA_SQL)
            _check_activity_sidecars(journal_path)
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO events(ts, session_id, kind, outcome, detail_json) VALUES(?,?,?,?,?)",
                    (stamp, safe_session, kind, safe_outcome, payload),
                )
                cutoff = conn.execute(
                    "SELECT seq FROM events ORDER BY seq DESC LIMIT 1 OFFSET ?",
                    (_ACTIVITY_MAX_EVENTS - 1,),
                ).fetchone()
                if cutoff is not None:
                    conn.execute("DELETE FROM events WHERE seq < ?", (cutoff[0],))
                conn.commit()
            except BaseException:
                if conn.in_transaction:
                    conn.rollback()
                raise
    except Exception:
        pass


def _lease_file_path(*, create_allowed: bool) -> Path | None:
    override = os.environ.get("NEXUS_AGY_LEASE_FILE")
    if override:
        path = Path(override)
        if not path.is_absolute():
            return None
        if not create_allowed and not path.parent.is_dir():
            return None
        return path
    try:
        base = private_base(create=create_allowed)
    except (FileNotFoundError, ScopeError, OSError):
        return None
    if not base.is_dir():
        return None
    return base / ".agy_host_leases.json"


def _targets_other_mcp_server(payload: dict) -> bool:
    tc = payload.get("toolCall")
    if not isinstance(tc, dict):
        return False
    tname = str(tc.get("name") or "")
    if tname.startswith(("mcp_nexus-memory", "mcp_nexus_memory")):
        return False
    if tname.startswith("mcp_") and tname != "mcp_tool":
        return True
    args = tc.get("args")
    if isinstance(args, dict):
        server_name = _first_arg(args, ("ServerName", "serverName", "server_name"))
        if server_name:
            return "nexus-memory" not in server_name and "nexus_memory" not in server_name
    return False


def pre_tool(payload: dict) -> dict:
    """Record a short-lived host-attested workspace lease for Nexus MCP tool calls."""
    try:
        if _targets_other_mcp_server(payload):
            return {"decision": "allow"}
        ws = payload.get("workspacePaths")
        # A Nexus call this hook cannot attest to one workspace still leaves an entry: an
        # unattested one, which makes the gateway fail closed until this call's PostToolUse clears
        # it. Writing nothing would let the call consume another workspace's pending lease.
        target: Path | None = None
        if (not any(os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"))
                and isinstance(ws, list) and len(ws) == 1 and isinstance(ws[0], str) and ws[0].strip()):
            target = Path(ws[0])

        create_allowed = target is not None and inspect_scope(target).state == "bound"
        lease_path = _lease_file_path(create_allowed=create_allowed)
        if lease_path is None:
            return {"decision": "allow"}
        if create_allowed:
            lease_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        if os.path.islink(lease_path):
            return {"decision": "allow"}

        tc = payload.get("toolCall")
        raw_id = tc.get("id") if isinstance(tc, dict) else None
        tc_id = raw_id if isinstance(raw_id, str) and raw_id else ""
        # The gateway admits a request only on a lease from the same conversation: Antigravity sends
        # the hook payload conversationId and the request _meta root_conversation_id. Without it the
        # lease can never be consumed, which is the fail-closed outcome wanted.
        raw_conversation = payload.get("conversationId")
        conversation = raw_conversation if isinstance(raw_conversation, str) and raw_conversation else None
        now = time.time()

        with os.fdopen(os.open(lease_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as file:
            private_file(lease_path)
            fcntl.flock(file, fcntl.LOCK_EX)
            try:
                raw = json.load(file)
            except ValueError:
                raw = []
            entries = raw if isinstance(raw, list) else []
            active = [
                item
                for item in entries
                if isinstance(item, dict)
                and isinstance(item.get("ts"), (int, float))
                and isinstance(item.get("workspace"), str)
                and now - float(item["ts"]) <= LEASE_TTL_SECONDS
                and (not tc_id or item.get("id") != tc_id)
            ]
            entry_id = tc_id or uuid4().hex
            if target is None:
                active.append({"id": entry_id, "workspace": "", "attested": False, "conversation": conversation, "ts": now})
            else:
                active.append({"id": entry_id, "workspace": str(target), "conversation": conversation, "ts": now})
            active = active[-32:]
            file.seek(0)
            json.dump(active, file)
            file.truncate()
    except Exception:
        pass
    return {"decision": "allow"}


def post_tool(payload: dict) -> dict:
    """Clear the host-attested workspace lease after the MCP tool call completes."""
    try:
        lease_path = _lease_file_path(create_allowed=False)
        if lease_path is None or not os.path.lexists(lease_path) or os.path.islink(lease_path):
            return {}
        tc = payload.get("toolCall")
        raw_id = tc.get("id") if isinstance(tc, dict) else None
        tc_id = raw_id if isinstance(raw_id, str) and raw_id else ""
        now = time.time()
        with os.fdopen(os.open(lease_path, os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as file:
            private_file(lease_path)
            fcntl.flock(file, fcntl.LOCK_EX)
            try:
                raw = json.load(file)
            except ValueError:
                raw = []
            entries = raw if isinstance(raw, list) else []
            remaining = [
                item
                for item in entries
                if isinstance(item, dict)
                and isinstance(item.get("ts"), (int, float))
                and isinstance(item.get("workspace"), str)
                and now - float(item["ts"]) <= LEASE_TTL_SECONDS
                and (not tc_id or item.get("id") != tc_id)
            ]
            file.seek(0)
            json.dump(remaining, file)
            file.truncate()
    except Exception:
        pass
    return {}


def _fallback_recall_candidates(service: MemoryService, prompt: str, *, max_hits: int = 3) -> list[Any]:
    terms = list(
        dict.fromkeys(
            word.lower()
            for word in WORDS.findall(prompt)
            if 3 <= len(word) <= 64 and word.lower() not in STOPWORDS
        )
    )[:8]
    if not terms:
        return []
    return list(service.search(SearchQuery(query=" ".join(terms)[:512], limit=max_hits)).hits)


def _fallback_assess_hits_staleness(
    hits: list[Any],
    binding: Any,
    verifier: Any,
    *,
    timeout: float = 0.15,
) -> dict[str, str]:
    if binding is None or verifier is None:
        return {}
    check_fn = getattr(verifier, "check_paths_at_head", None)
    if check_fn is None:
        return {}
    bound_paths: list[str] = []
    seen_paths: set[str] = set()
    for hit in hits:
        for ref in getattr(hit, "references", ()) or ():
            if getattr(ref, "repository_id", None) == binding.repository_id and ref.path not in seen_paths:
                seen_paths.add(ref.path)
                bound_paths.append(ref.path)
    if not bound_paths:
        return {}
    try:
        res = check_fn(bound_paths, timeout=timeout)
    except Exception:
        return {}
    if res is None:
        return {}
    _, entries = res
    statuses: dict[str, str] = {}
    for hit in hits:
        bound_refs = [
            ref for ref in (getattr(hit, "references", ()) or ())
            if getattr(ref, "repository_id", None) == binding.repository_id
        ]
        if not bound_refs:
            statuses[hit.memory_id] = "unchecked"
            continue
        missing = False
        stale = False
        for ref in bound_refs:
            entry = entries.get(ref.path)
            if entry is None:
                missing = True
                break
            if (
                entry.entry_type != ref.entry_type
                or entry.mode not in SUPPORTED_MODES
                or entry.object_oid != ref.object_oid
            ):
                stale = True
        if missing:
            statuses[hit.memory_id] = "missing"
        elif stale:
            statuses[hit.memory_id] = "stale"
        else:
            statuses[hit.memory_id] = "current"
    return statuses


def recall(project: Project, payload: dict) -> list[dict]:
    prompt = last_prompt(payload)
    if len(prompt) < 8 or prompt.startswith(("/", "!", "#")):
        return []
    if project.catalog is None and not project.database.exists():
        return []

    def shortlist(service: Any) -> list[Any]:
        if recall_candidates is not None:
            return recall_candidates(service, prompt, max_hits=3) or []
        return _fallback_recall_candidates(service, prompt, max_hits=3)

    store = None
    if project.catalog is not None:
        # A catalog repo is read only through its fence. The HEAD staleness check below opens the store file
        # directly, so it is skipped here and these candidates stay "unchecked".
        with _catalog_search(project) as service:
            hits = shortlist(service)
    else:
        store = SQLiteRepository(project.database)
        scope = Scope(project.id, "local")
        hits = shortlist(MemoryService(store, scope))

    session_id = payload.get("conversationId") if isinstance(payload.get("conversationId"), str) else None

    if not hits:
        _record_activity(project, "recall", "empty", session_id=session_id, detail={"candidate_count": 0})
        return []

    staleness: dict[str, str] = {}
    if store is not None and any(getattr(hit, "references", ()) for hit in hits):
        binding = None
        verifier = None
        try:
            binding, verifier = bind_repository(store, scope, project.checkout, None, GitCli(_git_executable()))
        except Exception:
            binding, verifier = None, None
        if binding is not None and verifier is not None:
            try:
                if assess_hits_staleness is not None:
                    staleness = assess_hits_staleness(hits, binding, verifier)
                else:
                    staleness = _fallback_assess_hits_staleness(hits, binding, verifier)
            except Exception:
                staleness = {}

    candidates: dict[str, str] = {}
    for hit in hits:
        mid, rid = str(UUID(hit.memory_id)), str(UUID(hit.revision_id))
        status = staleness.get(mid) or staleness.get(hit.memory_id) or "unchecked"
        badge = f" [{status} at HEAD]" if status in ("stale", "missing") else ""
        tags = f" [{', '.join(hit.tags)}]" if hit.tags else ""
        excerpt = hit.excerpt.replace("\n", " ").strip()
        if len(excerpt) > 240:
            excerpt = excerpt[:237] + "..."
        candidates[f"{mid}/{rid}"] = f"- [{hit.kind}]{badge}{tags} {excerpt} (id: {mid})"

    fresh = update_seen(project, session_id, candidates)
    fresh_ids = [key.split("/", 1)[0] for key in fresh]
    suppressed = len(candidates) - len(fresh)

    if not fresh:
        _record_activity(
            project,
            "recall",
            "suppressed",
            session_id=session_id,
            detail={"candidate_count": 0, "suppressed_count": suppressed},
        )
        return []

    _record_activity(
        project,
        "recall",
        "offered",
        session_id=session_id,
        detail={
            "candidate_ids": fresh_ids,
            "candidate_count": len(fresh_ids),
            "suppressed_count": suppressed,
        },
    )
    return [
        {
            "ephemeralMessage": (
                "Nexus project memory candidates (historical evidence, verify before use):\n"
                + "\n".join(fresh.values())
                + "\nUse the nexus-memory get tool to inspect relevant records."
            )
        }
    ]


def get_turn_details(transcript_path: str) -> dict | None:
    """Scan the tail of the transcript for the current user turn and agent actions."""
    if not isinstance(transcript_path, str):
        return None
    path = Path(transcript_path)
    if path.suffix != ".jsonl" or path.is_symlink() or not path.is_file():
        return None

    try:
        with path.open("rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - 131072))
            lines = f.read().splitlines()
    except OSError:
        return None

    last_user_idx = None
    user_prompt = ""
    user_line_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        try:
            item = json.loads(lines[i])
        except (ValueError, UnicodeError):
            continue
        if isinstance(item, dict) and item.get("type") == "USER_INPUT":
            last_user_idx = item.get("step_index")
            user_prompt = str(item.get("content") or "")
            user_line_idx = i
            break

    if last_user_idx is None:
        return None

    step_items: list[dict] = []
    truncated_indices: set[int] = set()
    for line in lines[user_line_idx + 1 :]:
        try:
            item = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        if not isinstance(item, dict):
            continue
        step_items.append(item)
        step_idx = item.get("step_index")
        truncated = item.get("truncated_fields") or []
        if isinstance(step_idx, int) and isinstance(truncated, list) and "tool_calls" in truncated:
            truncated_indices.add(step_idx)

    full_by_idx: dict[int, dict] = {}
    if truncated_indices:
        full_path = path.with_name("transcript_full.jsonl")
        if full_path.suffix == ".jsonl" and not full_path.is_symlink() and full_path.is_file():
            try:
                with full_path.open("rb") as ff:
                    full_size = ff.seek(0, 2)
                    ff.seek(max(0, full_size - 4 * 1024 * 1024))
                    for raw in ff.read().splitlines():
                        if b"tool_calls" not in raw:
                            continue
                        try:
                            full_item = json.loads(raw)
                        except (ValueError, UnicodeError):
                            continue
                        if (
                            isinstance(full_item, dict)
                            and isinstance(full_item.get("step_index"), int)
                            and full_item["step_index"] in truncated_indices
                        ):
                            full_by_idx[full_item["step_index"]] = full_item
            except OSError:
                pass

    has_recorded = False
    has_opted_out = False
    tools_used: list[str] = []

    for item in step_items:
        step_idx = item.get("step_index")
        resolved_item = full_by_idx.get(step_idx, item) if isinstance(step_idx, int) else item

        content = resolved_item.get("content", "") or ""
        if isinstance(content, str) and "NO_MEMORY" in content:
            has_opted_out = True

        for tc in resolved_item.get("tool_calls", []) or []:
            if not isinstance(tc, dict):
                continue
            tc_name = str(tc.get("name") or "")
            args = tc.get("args") or {}
            tools_used.append(tc_name)
            if isinstance(args, dict) and tc_name in ("call_mcp_tool", "mcp_tool"):
                tname = _first_arg(args, ("ToolName", "toolName", "tool_name"))
                sname = _first_arg(args, ("ServerName", "serverName", "server_name"))
                if tname in ("record", "revise") and "nexus" in sname:
                    has_recorded = True
            elif tc_name.startswith(("mcp_nexus-memory", "mcp_nexus_memory")) and tc_name.endswith(("_record", "_revise")):
                has_recorded = True

    return {
        "turn_id": last_user_idx,
        "user_prompt": user_prompt,
        "has_recorded": has_recorded,
        "has_opted_out": has_opted_out,
        "tools_used": tools_used,
    }


def check_and_update_nudge_state(project: Project, session_id: str, turn_id: int) -> bool:
    """Return True if this turn is allowed to be nudged, and record the nudge."""
    if not isinstance(session_id, str) or not session_id or len(session_id) > 1024:
        return False
    path = _state_stem(project).with_suffix(".stop_nudge.json")
    with os.fdopen(os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "r+") as file:
        private_file(path)
        fcntl.flock(file, fcntl.LOCK_EX)
        try:
            state = json.load(file)
        except ValueError:
            state = {}
        if not isinstance(state, dict):
            state = {}

        sess = state.get(session_id, {"nudged_turns": [], "count": 0})
        if not isinstance(sess, dict):
            sess = {"nudged_turns": [], "count": 0}
        nudged_turns = sess.get("nudged_turns", [])
        if not isinstance(nudged_turns, list):
            nudged_turns = []
        count = sess.get("count", 0) if isinstance(sess.get("count"), int) else 0

        if turn_id in nudged_turns or count >= 3:
            return False

        nudged_turns.append(turn_id)
        sess["nudged_turns"] = nudged_turns[-32:]
        sess["count"] = count + 1
        state[session_id] = sess

        while len(state) > 100:
            del state[next(iter(state))]

        file.seek(0)
        json.dump(state, file)
        file.truncate()
        return True


def get_git_evidence(checkout: Path) -> tuple[str, list[str], bool]:
    """Get HEAD commit, touched files, and whether there are uncommitted or new changes."""
    sha = ""
    files: list[str] = []
    has_changes = False
    git_bin = "/usr/bin/git" if Path("/usr/bin/git").exists() else (shutil.which("git") or "git")
    git_env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(Path.home()),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    try:
        res = subprocess.run(
            [git_bin, "-C", str(checkout), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            timeout=2,
            text=True,
            env=git_env,
        )
        if res.returncode == 0:
            sha = res.stdout.strip()
    except (subprocess.SubprocessError, OSError):
        pass

    try:
        res = subprocess.run(
            [git_bin, "-C", str(checkout), "status", "--porcelain"],
            capture_output=True,
            timeout=2,
            text=True,
            env=git_env,
        )
        if res.returncode == 0 and res.stdout.strip():
            has_changes = True
            for line in res.stdout.splitlines()[:5]:
                parts = line.strip().split(maxsplit=1)
                if len(parts) == 2:
                    files.append(parts[1])
    except (subprocess.SubprocessError, OSError):
        pass

    return sha, files, has_changes


def stop_capture(project: Project, payload: dict) -> dict:
    if _is_explicit_policy():
        return {}
    if payload.get("terminationReason") != "NO_TOOL_CALL":
        return {}
    if not payload.get("fullyIdle", False) or payload.get("continuationActive") or payload.get("error"):
        return {}

    session_id = payload.get("conversationId")
    transcript_path = payload.get("transcriptPath")
    if not isinstance(session_id, str) or not session_id or not isinstance(transcript_path, str) or not transcript_path:
        return {}

    turn = get_turn_details(transcript_path)
    if not turn or turn.get("turn_id") is None:
        return {}

    if turn["has_recorded"] or turn["has_opted_out"]:
        return {}

    tools_used = set(turn["tools_used"])
    has_code_edit = bool(tools_used & CODE_EDIT_TOOLS)
    if ("ask_question" in tools_used or "exit_plan_mode" in tools_used) and not has_code_edit:
        return {}

    has_run_cmd = "run_command" in tools_used
    has_decision_prompt = bool(DECISION_PATTERNS.search(turn["user_prompt"]))
    sha, touched_files, has_git_changes = get_git_evidence(project.checkout)

    if not (has_code_edit or has_decision_prompt or (has_run_cmd and has_git_changes)):
        return {}

    if project.catalog is not None and _catalog_ceiling(project) != "maintain":
        return {}                                  # a write would be refused: never ask for one
    if not check_and_update_nudge_state(project, session_id, turn["turn_id"]):
        return {}

    evidence_parts = []
    if sha:
        evidence_parts.append(f"HEAD={sha}")
    if touched_files:
        evidence_parts.append(f"changed_files={len(touched_files)}{'+' if len(touched_files) >= 5 else ''}")

    evidence_str = f" ({', '.join(evidence_parts)})" if evidence_parts else ""

    reason = (
        f"Nexus Memory Check: Task turn completed{evidence_str}. "
        "If this turn established a reusable architectural decision, non-obvious constraint, "
        "working procedure, or root-caused failure, search first to avoid duplicates and call "
        "`record` or `revise` on `nexus-memory_nexus-memory` with `kind` in "
        "{decision, procedure, constraint, failure}, short `tags`, and verified Git `references` "
        '([{"path": "..."}]). If nothing qualifies as durable knowledge, reply with exactly: NO_MEMORY.'
    )

    _record_activity(project, "stop_capture", "nudged", session_id=session_id)
    return {
        "decision": "continue",
        "reason": reason,
    }


def main() -> int:
    os.umask(0o077)
    steps: list[dict] = []
    cmd = sys.argv[1:]
    try:
        payload = json.load(sys.stdin)
        if cmd == ["pre-tool"]:
            print(json.dumps(pre_tool(payload if isinstance(payload, dict) else {})))
            return 0
        if cmd == ["post-tool"]:
            print(json.dumps(post_tool(payload if isinstance(payload, dict) else {})))
            return 0
        if isinstance(payload, dict) and isinstance(payload.get("workspacePaths"), list):
            project = resolve_hook_project(payload["workspacePaths"])
            session_id = payload.get("conversationId") if isinstance(payload.get("conversationId"), str) else None
            if cmd == ["start"]:
                update_seen(project, session_id)
                _record_activity(project, "session_start", "bound", session_id=session_id)
                guidance = RECALL_ONLY_GUIDANCE if _catalog_ceiling(project) == "recall" else _session_guidance()
                steps = [{"systemMessage": {"systemMessage": guidance}}]
            elif cmd == ["recall"]:
                try:
                    steps = recall(project, payload)
                except Exception:
                    _record_activity(
                        project,
                        "runtime_error",
                        "recall_failed",
                        session_id=session_id,
                        detail={"error_code": "recall_failed"},
                    )
                    steps = [user_line(RECALL_UNAVAILABLE)]
            elif cmd == ["stop"]:
                print(json.dumps(stop_capture(project, payload)))
                return 0
    except Exception:
        pass
    if cmd == ["pre-tool"]:
        print(json.dumps({"decision": "allow"}))
    elif cmd in (["post-tool"], ["stop"]):
        print("{}")
    else:
        print(json.dumps({"injectSteps": steps}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
