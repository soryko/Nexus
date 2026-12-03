#!/usr/bin/env python3
"""Bind a portable Antigravity plugin stdio connection to its verified single root."""
from __future__ import annotations

import argparse
import fcntl
import importlib.metadata
import json
import os
import shlex
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import anyio
from mcp import types

from nexus_memory.activity import ActivityJournal
from nexus_memory.domain.errors import NexusError, OperationFailure
from nexus_memory.domain.models import Scope, space_tag, with_space
from nexus_memory.git.cli import GitCli
from nexus_memory.git.identity import bind_repository
from nexus_memory.memory import MemoryService
from nexus_memory.storage import SQLiteRepository
from nexus_memory.transport.mcp_server import _AUTONOMOUS, _EXPLICIT, StatusOutput, _operation_error, create_server

SCRIPTS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS_DIR))
from project_scope import (  # noqa: E402
    ScopeDiagnosis,
    ScopeError,
    inspect_scope,
    mint_grant,
    private_base,
    private_file,
)
from project_scope import resolve as _resolve  # noqa: E402


def resolve(workspace: Path) -> Any:
    """This gateway reaches a catalog repo only through a per-project broker (see GuardedService)."""
    return _resolve(workspace, allow_catalog=True)


# The legacy tools a catalog repo answers, through the catalog's fence. The rest (compare_at_head,
# spaces, the Atlas app) still need a per-project database and are refused for a catalog repo.
CATALOG_TOOLS = frozenset({"record", "revise", "forget", "get", "history", "search", "status"})
WITHDRAWN = frozenset({"grant_revoked", "space_not_mounted"})

LEASE_TTL_SECONDS = 10.0
# Antigravity puts the calling conversation's id in every tools/call request's _meta and hands the
# same id to hooks as payload conversationId. Observed on Antigravity App 2.35.0 (2026-11-24,
# benchmarks/agy_correlation/FINDINGS-2026-11-24.md): conversation_id equals the hook's
# conversationId for top-level conversations and subagents alike; root_conversation_id names the
# top-level conversation, so it differs inside a subagent and is only a fallback for hosts that
# send nothing else (CLI v1.4.4 documents it). A request consumes only a lease from its own
# conversation, so a call whose hook never ran cannot take a lease written for another
# conversation, which may be another project.
CONVERSATION_META = "antigravity.google/conversation_id"
ROOT_CONVERSATION_META = "antigravity.google/root_conversation_id"
PARENT_CONVERSATION_META = "antigravity.google/parent_conversation_id"
# The read-only tools the Atlas MCP App (tools/mcp_apps_ui/src/atlas.js) calls itself. Those calls
# come from the app, not the model, so no PreToolUse hook writes a host lease for them. A leased
# open_atlas grants them lease-free for its project only, for a fixed window that use does not
# extend; reopening Atlas renews it. Writes and every other tool still need a lease or roots.
ATLAS_UI_TOOLS = frozenset({"get", "history", "search", "compare_at_head"})
ATLAS_UI_GRANT_SECONDS = 300.0
# An inline memory card's "Verify at HEAD" calls compare_at_head itself. A leased get or
# compare_at_head grants that one check for the same memory and project, for the same window.
CARD_GRANT_SOURCES = frozenset({"get", "compare_at_head"})
CARD_GRANT_LIMIT = 64


def _configured_policy():
    if os.environ.get("NEXUS_CAPTURE_POLICY", "").strip().lower() == "explicit":
        return _EXPLICIT
    return _AUTONOMOUS


def _service_version() -> str:
    try:
        return importlib.metadata.version("nexus-memory")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def root_path(roots: list[Any]) -> str:
    if len(roots) != 1:
        raise ScopeError("one workspace root is required")
    uri = urlsplit(str(roots[0].uri))
    if uri.scheme != "file" or uri.netloc not in ("", "localhost") or uri.query or uri.fragment:
        raise ScopeError("workspace must be a local file URI")
    path = unquote(uri.path, errors="strict")
    if not Path(path).is_absolute() or path.startswith("//"):
        raise ScopeError("workspace must be an absolute local directory")
    return path


def _refuse_git_env_overrides() -> None:
    if any(os.environ.get(key) for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
        raise ScopeError("Git workspace override is ambiguous")


def _verify_env_signals_agree(checkout: Path) -> None:
    for key in ("WORKSPACE_DIR", "AGY_WORKSPACE", "PROJECT_DIR"):
        val = os.environ.get(key)
        if val:
            if resolve(Path(val)).checkout != checkout:
                raise ScopeError("host workspace disagrees with active checkout")


def _launcher_cmd(kind: str, checkout: Path | None, project_id: str | None) -> str | None:
    launcher = SCRIPTS_DIR / "launcher.py"
    if kind == "device_drift" and checkout is not None and project_id is not None:
        return (
            f"{shlex.quote(sys.executable)} -I {shlex.quote(str(launcher))} "
            f"recover {shlex.quote(str(checkout))} "
            f"--expected-project-id {shlex.quote(project_id)}"
        )
    if kind == "unenrolled" and checkout is not None:
        return (
            f"{shlex.quote(sys.executable)} -I {shlex.quote(str(launcher))} "
            f"enroll {shlex.quote(str(checkout))}"
        )
    return None


def _diagnostic_status_result(
    *,
    scope_state: str,
    message: str,
    diag: ScopeDiagnosis | None = None,
) -> types.CallToolResult:
    project_id = diag.project_id if diag else None
    recorded_device = diag.recorded_device if diag else None
    observed_device = diag.observed_device if diag else None
    # enroll and recover accept only the main checkout (main_common), which is the common Git
    # directory's parent; diag.checkout is the active, possibly linked, worktree.
    main_checkout = diag.common.parent if (diag and diag.common is not None) else None
    recover_command = _launcher_cmd("device_drift", main_checkout, project_id) if scope_state == "device_drift" else None
    enroll_command = _launcher_cmd("unenrolled", main_checkout, None) if scope_state == "unenrolled" else None

    payload = {
        "scope_state": scope_state,
        "durable_storage": "unavailable",
        "message": message,
        "project_id": project_id,
        "recorded_device": recorded_device,
        "observed_device": observed_device,
        "recover_command": recover_command,
        "enroll_command": enroll_command,
        "sqlite_version": sqlite3.sqlite_version,
        "service_version": _service_version(),
        "capture_policy": _configured_policy().name,
    }
    return types.CallToolResult(
        is_error=False,
        structured_content=payload,
        content=[types.TextContent(type="text", text=json.dumps(payload))],
    )


TRACE_ENV = "NEXUS_GATEWAY_TRACE"


def _trace(event: str, **fields: Any) -> None:
    """Test-only: when NEXUS_GATEWAY_TRACE names an absolute file, append one JSON line saying how a
    call's admission went. It carries the host's capability, roots and lease outcomes and an error's
    type and text, never tool arguments or memory content. Unset (the default), it does nothing."""
    path = os.environ.get(TRACE_ENV)
    if not path or not os.path.isabs(path):
        return
    try:
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "a") as file:
            file.write(json.dumps({"t": round(time.time(), 3), "event": event, **fields}, default=str) + "\n")
    except OSError:
        pass


def _client_facts(ctx: Any) -> dict[str, Any]:
    params = getattr(ctx.session, "client_params", None)
    info = getattr(params, "client_info", None) or getattr(params, "clientInfo", None)
    request = getattr(ctx, "params", None)
    meta = request.get("_meta") if isinstance(request, dict) else getattr(request, "meta", None)
    if not isinstance(meta, dict):
        meta = getattr(ctx, "meta", None)
    return {"client": getattr(info, "name", None), "client_version": getattr(info, "version", None),
            "meta_keys": sorted(meta) if isinstance(meta, dict) else []}


def denied(code: str = "project_scope_unavailable", message: str | None = None) -> types.CallToolResult:
    error = {
        "code": code,
        "message": message or "A single verified project root is required; reconnect after changing workspaces.",
    }
    return types.CallToolResult(
        is_error=True,
        structured_content=error,
        content=[types.TextContent(type="text", text=f"{code}: {error['message']}")],
    )


class ConcurrentRootsChange(ScopeError):
    """The roots changed while a call was resolving them: refuse this call, retry on the next."""


def _lease_file_path() -> Path | None:
    override = os.environ.get("NEXUS_AGY_LEASE_FILE")
    if override:
        path = Path(override)
        return path if path.is_absolute() else None
    try:
        return private_base(create=False) / ".agy_host_leases.json"
    except (FileNotFoundError, ScopeError, OSError):
        return None


def _consume_host_lease(
    conversation: str | None, lease_ttl: float = LEASE_TTL_SECONDS
) -> tuple[str, str | None, str | None]:
    if conversation is None:
        return ("missing", None, None)
    lease_path = _lease_file_path()
    if lease_path is None or not os.path.lexists(lease_path):
        return ("missing", None, None)
    with os.fdopen(os.open(lease_path, os.O_RDWR | os.O_NOFOLLOW, 0o600), "r+") as file:
        private_file(lease_path)
        fcntl.flock(file, fcntl.LOCK_EX)
        try:
            raw = json.load(file)
        except ValueError:
            raw = []
        entries = raw if isinstance(raw, list) else []
        now = time.time()
        live = [
            item
            for item in entries
            if isinstance(item, dict)
            and isinstance(item.get("ts"), (int, float))
            and now - float(item["ts"]) <= lease_ttl
        ]
        # Entries of other conversations are kept for their own requests but never considered here.
        others = [item for item in live if item.get("conversation") != conversation]
        mine = [item for item in live if item.get("conversation") == conversation]
        unattested = [item for item in mine if item.get("attested") is False]
        active = [
            item
            for item in mine
            if item.get("attested") is not False
            and isinstance(item.get("workspace"), str)
            and item["workspace"].strip()
        ]
        if unattested:
            # A Nexus call is in flight whose hook could not name one workspace. This request may
            # be that call, so no pending lease can be taken as evidence for it: fail closed.
            file.seek(0)
            json.dump(others + active + unattested, file)
            file.truncate()
            return (
                "ambiguous",
                None,
                "A Nexus tool call without a single attested workspace is in flight; retry in a single workspace.",
            )
        if not active:
            file.seek(0)
            json.dump(others, file)
            file.truncate()
            return ("missing", None, None)

        distinct = {os.path.realpath(item["workspace"]) for item in active}
        if len(distinct) > 1:
            file.seek(0)
            json.dump(others + active, file)
            file.truncate()
            return (
                "ambiguous",
                None,
                "Multiple workspaces have concurrent MCP tool calls in flight; retry in a single workspace.",
            )

        popped = active.pop(0)
        file.seek(0)
        json.dump(others + active, file)
        file.truncate()
        return ("ok", popped["workspace"], None)


class GuardedService:
    """Keep the original tool handlers; admit every call against fresh client roots or host leases."""

    def __init__(self, expected: Path | None, *, pinned_workspace: Path | None = None) -> None:
        self.expected = expected
        self.pinned_workspace = pinned_workspace
        self.project = None
        self.service: MemoryService | None = None
        self.journal: ActivityJournal | None = None
        self.database_path: Path | None = None
        self._services_by_project: dict[str, tuple[Any, MemoryService, ActivityJournal, Path]] = {}
        self.changed = False
        self.generation = 0
        self.lock = anyio.Lock()
        self._clock = time.monotonic
        # UI grants are keyed by the conversation that opened them and remember that conversation's
        # project: one gateway serves every conversation, so the gateway's current project says
        # nothing about which app a lease-free request came from.
        self._atlas_grants: dict[str, tuple[Any, float]] = {}  # conversation -> (project, expiry)
        self._card_grants: dict[tuple[str, str], tuple[Any, float]] = {}  # (conversation, memory) -> ...
        # Catalog repos: one broker per (project, role), each on its own minted grant. A subagent's
        # request (its conversation differs from the root conversation) uses a delegated, read-only grant.
        self._brokers: dict[tuple[str, str], Any] = {}

    def _prune(self, grants: dict) -> dict:
        now = self._clock()
        return {k: v for k, v in grants.items() if v[1] > now}

    def _ui_grant_project(self, ctx: Any, tool_name: str | None) -> Any:
        """The project a lease-free UI request may use, or None when its origin has no grant."""
        conversation = self._request_conversation(ctx)
        if conversation is None:
            return None
        now = self._clock()
        if tool_name in ATLAS_UI_TOOLS:
            grant = self._atlas_grants.get(conversation)
            if grant is not None and now < grant[1]:
                return grant[0]
        if tool_name == "compare_at_head":
            memory_id = self._memory_id_argument(ctx)
            grant = self._card_grants.get((conversation, memory_id)) if memory_id else None
            if grant is not None and now < grant[1]:
                return grant[0]
        return None

    def _grant_ui(self, ctx: Any, tool_name: str | None, project: Any) -> None:
        conversation = self._request_conversation(ctx)
        if conversation is None:
            return
        expires = self._clock() + ATLAS_UI_GRANT_SECONDS
        if tool_name == "open_atlas":
            self._atlas_grants = self._prune(self._atlas_grants)
            self._atlas_grants[conversation] = (project, expires)
        if tool_name in CARD_GRANT_SOURCES:
            memory_id = self._memory_id_argument(ctx)
            if memory_id is not None:
                grants = self._prune(self._card_grants)
                grants.pop((conversation, memory_id), None)
                grants[(conversation, memory_id)] = (project, expires)
                while len(grants) > CARD_GRANT_LIMIT:
                    del grants[next(iter(grants))]
                self._card_grants = grants

    def __getattr__(self, name: str) -> Any:
        if self.service is None:
            raise ScopeError("project scope is unbound")
        return getattr(self.service, name)

    def _bind_project(self, project: Any) -> None:
        if project.catalog is not None:
            self.project, self.service, self.journal, self.database_path = project, None, None, None
            return
        cached = self._services_by_project.get(project.id)
        if cached is None or cached[0] != project:
            store = SQLiteRepository(project.database)
            scope = Scope(project.id, "local")
            git = GitCli() if GitCli.available() else None
            binding, verifier = bind_repository(store, scope, project.checkout, None, git)
            service = MemoryService(store, scope, binding, verifier)
            journal = ActivityJournal(ActivityJournal.path_for_store(project.database))
            cached = (project, service, journal, project.database)
            self._services_by_project[project.id] = cached
        self.project, self.service, self.journal, self.database_path = cached

    def _role(self, ctx: Any) -> str:
        params = getattr(ctx, "params", None)
        meta = params.get("_meta") if isinstance(params, dict) else getattr(params, "meta", None)
        if not isinstance(meta, dict):
            meta = getattr(ctx, "meta", None)
        # Root only on positive evidence: Antigravity sends both ids on every call (2.35.0,
        # benchmarks/agy_correlation), equal in the root conversation, and adds a parent id inside a
        # subagent. Anything else, including a call with no _meta at all, gets a read-only grant.
        if isinstance(meta, dict):
            own, root = meta.get(CONVERSATION_META), meta.get(ROOT_CONVERSATION_META)
            if (isinstance(own, str) and isinstance(root, str) and own and own == root
                    and not meta.get(PARENT_CONVERSATION_META)):
                return "root"
        return "delegated"

    def _broker(self, project: Any, role: str) -> Any:
        from nexus_memory.transport.harnesses.generic import resume
        key = (project.id, role)
        broker = self._brokers.get(key)
        if broker is None:
            admin = [str(Path(sys.executable).with_name("nexus-memory-admin"))]
            grant = mint_grant(admin, project, "antigravity", role=role)
            try:
                broker = resume(project.catalog, grant, project.id, project.checkout)
            finally:
                grant.unlink(missing_ok=True)
            self._brokers[key] = broker
        return broker

    async def _catalog_call(self, ctx: Any, tool_name: str | None, project: Any) -> Any:
        """Answer a catalog repo's call through its broker: success is admitted, drained bytes."""
        if tool_name not in CATALOG_TOOLS:
            return denied("unsupported_for_catalog_repo",
                          "This tool is not available yet for a repo whose memory is in the project catalog.")
        params = getattr(ctx, "params", None)
        raw = params.get("arguments") if isinstance(params, dict) else getattr(params, "arguments", None)
        args = {k: v for k, v in (raw or {}).items() if v is not None}
        space = args.pop("space", None)
        if tool_name in ("record", "revise"):
            args["tags"] = list(with_space(tuple(args.get("tags") or ()), space))
        elif tool_name == "search" and space is not None:
            args["tags_all"] = [*(args.get("tags_all") or ()), space_tag(space)]
        role = self._role(ctx)

        def run() -> Any:
            broker = self._broker(project, role)
            envelope = broker.dispatch(tool_name, args)
            stale = isinstance(envelope, OperationFailure) and (
                envelope.code in WITHDRAWN
                or (envelope.code == "space_read_only" and role == "root" and tool_name in ("record", "revise", "forget")))
            if stale:
                # The registry admitted this call just now, so a withdrawn or narrowed grant is this process's
                # stale one (minted before a re-enable, or before the owner chose maintain). Mint once under
                # the current policy and retry; if the space is off, minting is refused and the call denied.
                self._brokers.pop((project.id, role), None)
                broker = self._broker(project, role)
                envelope = broker.dispatch(tool_name, args)
            if isinstance(envelope, OperationFailure):
                if envelope.code in WITHDRAWN:
                    self._brokers.pop((project.id, role), None)
                return _operation_error(envelope)
            try:
                text = broker.drain(envelope).decode("utf-8")
            except NexusError as error:
                return _operation_error(OperationFailure(error.code, False))
            body = json.loads(text)
            if tool_name == "status":
                # The legacy status shape: store facts plus the launch-bound ones. No path is reported.
                body.pop("lifecycle", None)
                body = StatusOutput.model_validate({
                    **body, "namespace": broker.binding.scope.namespace, "actor": broker.binding.scope.actor,
                    "service_version": _service_version(), "database_location_fingerprint": None,
                    **_configured_policy().metadata(), "usage_log": "off", "usage_events_written": None,
                    "usage_write_failures": None}).model_dump()
                text = json.dumps(body)
            return types.CallToolResult(content=[types.TextContent(type="text", text=text)],
                                        structured_content=body if isinstance(body, dict) else None)

        try:
            return await anyio.to_thread.run_sync(run)
        except (ScopeError, OSError, NexusError):
            return denied()

    def _tool_name(self, ctx: Any) -> str | None:
        params = getattr(ctx, "params", None)
        if isinstance(params, dict):
            name = params.get("name")
        else:
            name = getattr(params, "name", None)
        return name if isinstance(name, str) else None

    def _request_conversation(self, ctx: Any) -> str | None:
        """The request's conversation id from _meta, or None (then no lease can be matched)."""
        params = getattr(ctx, "params", None)
        meta = params.get("_meta") if isinstance(params, dict) else getattr(params, "meta", None)
        if not isinstance(meta, dict):
            meta = getattr(ctx, "meta", None)
        if not isinstance(meta, dict):
            return None
        for key in (CONVERSATION_META, ROOT_CONVERSATION_META):
            value = meta.get(key)
            if isinstance(value, str) and value:
                return value
        return None

    def _memory_id_argument(self, ctx: Any) -> str | None:
        params = getattr(ctx, "params", None)
        arguments = params.get("arguments") if isinstance(params, dict) else getattr(params, "arguments", None)
        value = arguments.get("memory_id") if isinstance(arguments, dict) else None
        return value if isinstance(value, str) and value else None

    async def authorize(self, ctx: Any, call_next: Any) -> Any:
        if ctx.method == "notifications/roots/list_changed":
            self.generation += 1
        if ctx.method != "tools/call":
            return await call_next(ctx)

        tool_name = self._tool_name(ctx)
        steps: dict[str, Any] = {"tool": tool_name}
        async with self.lock:
            if self.changed:
                _trace("refused", **steps, reason="connection_poisoned")
                return denied()
            host_lease_mode = False
            try:
                if os.environ.get(TRACE_ENV):
                    steps.update(_client_facts(ctx))
                epoch = self.generation
                _refuse_git_env_overrides()
                # A 2026-07-28 connection forbids server-initiated requests, so roots/list can never be
                # sent even when the client declares roots (agy CLI 1.5.17 does both; R4 probe, 29 Nov):
                # treat it as roots-less and admit through the hook's lease. A roots reply that fails or
                # stalls on a channel that can carry it still refuses.
                can_ask = getattr(ctx.session, "can_send_request", True)
                has_roots_cap = can_ask and ctx.session.check_client_capability(
                    types.ClientCapabilities(roots=types.RootsCapability())
                )
                steps["can_send_request"] = can_ask
                steps["has_roots_cap"] = has_roots_cap
                if has_roots_cap:
                    try:
                        with anyio.fail_after(3):
                            roots = await ctx.session.list_roots()
                    except BaseException as error:
                        steps["roots"] = type(error).__name__
                        raise

                    root_list = getattr(roots, "roots", []) or []
                    steps["roots"] = len(root_list)
                    if len(root_list) == 0:
                        if self.project is None and tool_name == "status":
                            return _diagnostic_status_result(
                                scope_state="empty",
                                message="No active workspace root advertised by client.",
                            )
                        raise ScopeError("one workspace root is required")
                    if len(root_list) > 1:
                        if self.project is None and tool_name == "status":
                            return _diagnostic_status_result(
                                scope_state="ambiguous",
                                message="Multiple workspace roots are open; select a single enrolled checkout.",
                            )
                        raise ScopeError("one workspace root is required")
                    raw_path = root_path(root_list)
                elif self.pinned_workspace is not None:
                    if not self.pinned_workspace.is_absolute():
                        raise ScopeError("workspace must be an absolute local directory")
                    raw_path = str(self.pinned_workspace)
                else:
                    host_lease_mode = True
                    lease_state, leased_path, lease_msg = _consume_host_lease(self._request_conversation(ctx))
                    steps["lease"] = lease_state
                    if lease_state == "ambiguous":
                        if tool_name == "status":
                            return _diagnostic_status_result(
                                scope_state="ambiguous",
                                message=lease_msg or "Multiple workspace roots are active.",
                            )
                        return denied("project_scope_ambiguous", lease_msg)
                    if lease_state == "missing":
                        granted = self._ui_grant_project(ctx, tool_name)
                        if granted is not None:
                            diag = inspect_scope(granted.checkout)
                            if diag.state != "bound":
                                raise ScopeError(diag.message or "project scope unavailable")
                            _verify_env_signals_agree(granted.checkout)
                            if resolve(granted.checkout).id != granted.id:
                                raise ScopeError("granted project no longer matches its checkout")
                            self._bind_project(granted)
                            if granted.catalog is not None:
                                return await self._catalog_call(ctx, tool_name, granted)
                            return await call_next(ctx)
                        if tool_name == "status":
                            return _diagnostic_status_result(
                                scope_state="host_missing_roots",
                                message=(
                                    "MCP client did not advertise roots capability; global plugin MCP stays "
                                    "fail-closed without attested roots or an active host tool lease "
                                    "(Nexus Studio and hooks still receive workspace URIs natively). For hosts "
                                    "without MCP roots or hooks, add a workspace-scoped .agents/mcp_config.json "
                                    "launching `launch.mjs mcp --workspace /abs/path/to/repo`."
                                ),
                            )
                        raise ScopeError("client did not advertise roots")
                    if leased_path is None:
                        raise ScopeError("host tool lease unavailable")
                    raw_path = leased_path

                diag = inspect_scope(Path(raw_path))
                if diag.state == "eligible":
                    # The host attested this root (roots, a pin or a lease) and an approved folder covers
                    # it: register it on this first open, as the launcher does for other hosts.
                    _resolve(Path(raw_path), lazy=True, allow_catalog=True)
                    diag = inspect_scope(Path(raw_path))
                if diag.state == "disabled" and tool_name != "status":
                    # The owner turned Nexus off for this repo. That is not a workspace change, so the
                    # connection is not poisoned: calls are refused until the owner enables it again.
                    return denied("project_disabled", "Nexus is disabled for this repo.")
                if diag.state != "bound":
                    if self.project is not None and not host_lease_mode and diag.state != "disabled":
                        self.changed = True
                        raise ScopeError(diag.message or "project scope changed")
                    if tool_name == "status":
                        return _diagnostic_status_result(
                            scope_state=diag.state,
                            message=diag.message or f"Workspace state is {diag.state}.",
                            diag=diag,
                        )
                    if diag.state == "device_drift":
                        return denied(
                            "scope_device_drift",
                            diag.message or "APFS device drift detected; run owner recover command.",
                        )
                    if diag.state == "unenrolled":
                        return denied(
                            "project_not_enrolled",
                            "Workspace is not enrolled in Nexus project scope.",
                        )
                    raise ScopeError(diag.message or "project scope unavailable")

                project = resolve(Path(raw_path))
                _verify_env_signals_agree(project.checkout)

                if has_roots_cap and self.pinned_workspace is not None:
                    if resolve(self.pinned_workspace).id != project.id:
                        raise ScopeError("pinned workspace disagrees with client root")
                if self.project is not None and self.project != project and not host_lease_mode:
                    self.changed = True
                    raise ScopeError("project changed")
                if epoch != self.generation:
                    raise ConcurrentRootsChange("concurrent roots change")
                if self.expected is not None and resolve(self.expected).id != project.id:
                    raise ScopeError("workspace differs from configured project")

                self._bind_project(project)
                if host_lease_mode:
                    self._grant_ui(ctx, tool_name, project)

            except Exception as error:
                _trace("refused", **steps, error_type=type(error).__name__, error=str(error)[:300])
                if self.project is not None and not host_lease_mode:
                    if not isinstance(error, ConcurrentRootsChange):
                        self.changed = True
                    return denied()
                if tool_name == "status" and isinstance(error, ScopeError):
                    return _diagnostic_status_result(scope_state="invalid", message=str(error))
                return denied()
            _trace("admitted", **steps)
            if self.project is not None and self.project.catalog is not None:
                return await self._catalog_call(ctx, tool_name, self.project)
            return await call_next(ctx)


def _configured_tool_profile(explicit: str | None = None) -> str:
    candidate = (explicit if explicit is not None else os.environ.get("NEXUS_TOOL_PROFILE", "full")).strip().lower()
    return candidate if candidate in ("full", "lean") else "full"


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Antigravity MCP gateway for Nexus Memory.")
    parser.add_argument("expected_project", nargs="?", type=Path, default=None)
    parser.add_argument(
        "--workspace",
        type=Path,
        default=None,
        help="Owner-pinned absolute checkout path for workspace-local configs on hosts without MCP roots.",
    )
    parser.add_argument(
        "--tool-profile",
        choices=("full", "lean"),
        default=None,
        help="Tool surface profile: full (all 9 tools) or lean (search, get, record, revise).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    args = _parse_args(argv)
    guard = GuardedService(args.expected_project, pinned_workspace=args.workspace)
    server = create_server(
        guard,
        capture_policy=_configured_policy(),
        database=lambda: guard.database_path,
        activity_journal=lambda: guard.journal,
        enable_mcp_apps=True,
        tool_profile=_configured_tool_profile(args.tool_profile),
    )
    server.middleware.insert(0, guard.authorize)
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
