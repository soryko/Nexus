from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, replace
from datetime import UTC, datetime

from nexus_memory.domain.errors import (
    CommitNotFound,
    InvalidInput,
    InvalidReference,
    NexusError,
    PathNotInCommit,
    RepositoryMismatch,
    RepositoryUnbound,
    UnsupportedReferenceType,
    VerificationUnavailable,
)
from nexus_memory.domain.models import (
    DIGEST_VERSION,
    HEX,
    OBJECT_FORMATS,
    PATCH_DIGEST_VERSION,
    REFERENCE_DIGEST_VERSION,
    REPOSITORY_BOUND,
    SUPPORTED_MODES,
    UNSET,
    HeadComparison,
    HistoryPage,
    RevisionHit,
    MemoryInput,
    MemoryPatch,
    MemoryView,
    PurgeReport,
    ReferenceInput,
    RepositoryBinding,
    Scope,
    SearchPage,
    SearchQuery,
    SpaceSummary,
    StalenessStatus,
    StoreStatus,
    TreeEntry,
    VerifiedReference,
    WriteReceipt,
)
from nexus_memory.domain.spaces import _canonical as canonical_json, canonical_command_digest
from nexus_memory.secrets import assert_no_secrets
from nexus_memory.storage.repository import EXACT_COMMAND_VERSION, MemoryRepository, PreparedMutation, WriteContext

from .verifier import RepositoryVerifier


class MemoryService:
    DIGEST_VERSION = DIGEST_VERSION
    REFERENCE_DIGEST_VERSION = REFERENCE_DIGEST_VERSION
    PATCH_DIGEST_VERSION = PATCH_DIGEST_VERSION

    def __init__(self, repository: MemoryRepository, scope: Scope, binding: RepositoryBinding | None = None,
                 verifier: RepositoryVerifier | None = None, *, secret_scan: bool = True) -> None:
        self.repository = repository
        self.scope = scope
        self.binding = binding
        self.verifier = verifier
        self.secret_scan = secret_scan

    @staticmethod
    def _key(key: str) -> str:
        if not isinstance(key, str) or not key or len(key) > 128:
            raise InvalidInput("idempotency key must be nonempty and at most 128 characters")
        try:
            key.encode("utf-8")
        except UnicodeEncodeError as error:
            raise InvalidInput("idempotency key must be valid UTF-8") from error
        return key

    @staticmethod
    def _identifier(value: str, name: str) -> str:
        if not isinstance(value, str) or not value:
            raise InvalidInput(f"{name} must be a nonempty string")
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as error:
            raise InvalidInput(f"{name} must be valid UTF-8") from error
        return value

    @staticmethod
    def _digest(operation: str, target: str | None, expected: str | None, item: MemoryInput | None) -> str:
        """Version 1 of the canonical request digest.

        This function is frozen. A request carrying only milestone A's fields must keep
        hashing to the same value forever, or an idempotency key recorded before a
        migration would stop replaying its original receipt. A later version adds fields
        under a new function and a new DIGEST_VERSION, never by editing this one.
        """
        value = {"operation": operation, "target": target, "expected_revision": expected, "input": None}
        if item is not None:
            value["input"] = {"content": item.content, "kind": item.kind, "tags": item.tags, "source_uri": item.source_uri, "snapshot": item.snapshot}
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _digest_v2(operation: str, target: str | None, expected: str | None, item: MemoryInput) -> str:
        """Version 2: the version-1 fields plus the caller's reference input, never resolved OIDs.

        Hashing a resolved commit would make a retry of ``{path, commit: "HEAD"}`` after
        ``HEAD`` moved hash differently, and raise a conflict instead of replaying.
        """
        value = {
            "version": REFERENCE_DIGEST_VERSION, "operation": operation, "target": target,
            "expected_revision": expected,
            "input": {
                "content": item.content, "kind": item.kind, "tags": item.tags,
                "source_uri": item.source_uri, "snapshot": item.snapshot,
                "references": [{"commit": reference.commit, "path": reference.path} for reference in item.references],
            },
        }
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _digest_v3_patch(memory_id: str, expected_revision_id: str, patch: MemoryPatch) -> str:
        """Version 3: patch-style revise intent, distinguishing omitted fields from explicit clears."""
        supplied: dict[str, object] = {}
        if patch.content is not UNSET:
            supplied["content"] = patch.content
        if patch.kind is not UNSET:
            supplied["kind"] = patch.kind
        if patch.tags is not UNSET:
            supplied["tags"] = patch.tags
        if patch.source_uri is not UNSET:
            supplied["source_uri"] = patch.source_uri
        if patch.snapshot is not UNSET:
            supplied["snapshot"] = patch.snapshot
        if patch.references is not UNSET:
            supplied["references"] = [
                {"commit": reference.commit, "path": reference.path} for reference in patch.references  # type: ignore[union-attr]
            ]
        if patch.space is not UNSET:
            supplied["space"] = patch.space
        value = {
            "version": PATCH_DIGEST_VERSION,
            "operation": "revise",
            "target": memory_id,
            "expected_revision": expected_revision_id,
            "patch": supplied,
        }
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    def _request_digest(self, operation: str, target: str | None, expected: str | None, item: MemoryInput) -> tuple[str, int]:
        if item.references:
            return self._digest_v2(operation, target, expected, item), REFERENCE_DIGEST_VERSION
        return self._digest(operation, target, expected, item), DIGEST_VERSION

    @staticmethod
    def _accept(path: str, entries: tuple[TreeEntry, ...]) -> TreeEntry:
        """Tree-entry acceptance: one record, byte-equal pathname, blob, supported mode.

        Non-empty output proves only that *something* matched a pathspec. Absence is
        empty output, so it is read here and never from an exit status.
        """
        if len(entries) != 1:
            raise PathNotInCommit("path is not in that commit")
        entry = entries[0]
        if entry.path != path:
            raise PathNotInCommit("path is not in that commit")
        if entry.entry_type != "blob" or entry.mode not in SUPPORTED_MODES:
            raise UnsupportedReferenceType("reference is not a regular tracked file")
        return entry

    def _resolve_one(self, spec: str) -> str:
        assert self.binding is not None and self.verifier is not None
        width = OBJECT_FORMATS[self.binding.object_format]
        if HEX.fullmatch(spec) and len(spec) in OBJECT_FORMATS.values() and len(spec) != width:
            raise InvalidReference("commit OID width does not match the repository object format")
        oid = self.verifier.resolve_commit(spec)
        if oid is None:
            raise CommitNotFound("commit not found in the bound repository")
        if not HEX.fullmatch(oid) or len(oid) != width:
            raise RepositoryMismatch("repository object format differs from the registered one")
        return oid

    def _resolve_specs(self, references: tuple[ReferenceInput, ...]) -> dict[str, str]:
        """Each distinct effective spec exactly once. One spec cannot split across two commits."""
        resolved: dict[str, str] = {}
        for reference in references:
            spec = reference.effective_spec
            if spec not in resolved:
                resolved[spec] = self._resolve_one(spec)
        return resolved

    def _verify(self, references: tuple[ReferenceInput, ...]) -> tuple[VerifiedReference, ...]:
        """Resolve each distinct effective spec exactly once, then check every path against it.

        Runs before the write transaction opens: no subprocess is ever spawned while the
        write lock is held. When the result is not the one that commits, it is discarded.

        The binding is confirmed first and again last, and only here. Every reference in
        this batch is stamped with ``binding.repository_id``, so the identity has to be
        true now rather than at launch; a retry is answered from its receipt before this
        runs, which is what keeps a replay working after the checkout has changed
        underneath.

        The window between those two confirmations is the contract's one assumption. Each
        git command resolves the bound pathname afresh, so a single check up front only
        proves what was there when it ran: a checkout replaced immediately after it was
        observed had the replacement's commits stamped with the departed repository's
        identity. Bracketing refuses any replacement still in place when the batch is
        done, which is every relocation that is not undone within the window. It is not
        atomicity, and no check here can be: a swap reverted inside the window stays
        invisible, so the binding assumes the checkout is not relocated concurrently with
        a verifying write.
        """
        if self.binding is None or self.verifier is None:
            raise VerificationUnavailable("reference verification is unavailable in this mode")
        self.verifier.check_identity()
        resolved = self._resolve_specs(references)
        checked_at = datetime.now(UTC).isoformat()
        verified: dict[tuple[str, str], VerifiedReference] = {}
        for reference in references:
            commit_oid = resolved[reference.effective_spec]
            if (commit_oid, reference.path) in verified:
                continue  # two specs resolved to one commit: one observation, one row
            entry = self._accept(reference.path, self.verifier.tree_entries(commit_oid, reference.path))
            verified[(commit_oid, reference.path)] = VerifiedReference(
                self.binding.repository_id, commit_oid, reference.path, entry.object_oid,
                entry.entry_type, entry.mode, checked_at,
            )
        # Nothing above is written until the checkout answers for itself a second time.
        # Still before the write lock: no subprocess is spawned while it is held.
        self.verifier.check_identity()
        return tuple(sorted(verified.values(), key=lambda item: (item.commit_oid, item.path)))

    def _prepare(self, operation: str, target: str | None, expected: str | None, item: MemoryInput | None,
                 key: str, context: WriteContext | None) -> PreparedMutation:
        # Every write path (the legacy server and the v2 broker alike) prepares here, so the secret check
        # runs before any receipt lookup, verification or commit on all of them.
        if item is not None:
            self._check_secrets_input(item)
        key = self._key(key)
        if operation != "record":
            target = self._identifier(target, "memory_id")
            expected = self._identifier(expected, "expected_revision_id")
        digest, version = (self._request_digest(operation, target, expected, item) if item is not None
                           else (self._digest(operation, target, expected, None), DIGEST_VERSION))
        command_digest = compat_json = sources_json = replay = None
        if context is not None:
            if key != context.operation.operation_key:
                raise InvalidInput("operation key differs from context")
            if operation == "forget" and any(value is not None for value in (
                context.compat_metadata, context.publication_sources, context.visibility_role,
            )):
                raise InvalidInput("forget does not create revision provenance")
            # Use one snapshot for the wrapper, durable JSON and in-transaction checks.
            metadata = deepcopy(context.compat_metadata)
            if context.publication_sources is not None:
                context = replace(context, publication_sources=tuple(context.publication_sources))
            sources = (None if context.publication_sources is None else
                       {"version": 1, "sources": [asdict(ref) for ref in context.publication_sources]})
            command_digest = canonical_command_digest(EXACT_COMMAND_VERSION, "exact", {
                "space_id": context.space_id, "legacy_digest": digest, "legacy_digest_version": version,
                "compat_metadata": metadata, "publication_sources": sources,
                "visibility_role": context.visibility_role,
            })
            if metadata is not None:
                compat_json = canonical_json(metadata)
            if sources is not None:
                sources_json = canonical_json(sources)
            replay = self.repository.receipt_for_operation(self.scope, context.operation, command_digest)
        elif item is not None and item.references:
            replay = self.repository.receipt(self.scope, key, digest)
        verified = self._verify(item.references) if item and item.references and not replay else ()
        return PreparedMutation(self.scope, operation, target, expected, item, key, digest, version,
                                verified, context, command_digest, replay, compat_json, sources_json)

    def prepare_record(self, input: MemoryInput, idempotency_key: str,
                       context: WriteContext | None = None) -> PreparedMutation:
        return self._prepare("record", None, None, input, idempotency_key, context)

    def prepare_revise(self, memory_id: str, expected_revision_id: str, input: MemoryInput, idempotency_key: str,
                       context: WriteContext | None = None) -> PreparedMutation:
        return self._prepare("revise", memory_id, expected_revision_id, input, idempotency_key, context)

    def prepare_forget(self, memory_id: str, expected_revision_id: str, idempotency_key: str,
                       context: WriteContext | None = None) -> PreparedMutation:
        return self._prepare("forget", memory_id, expected_revision_id, None, idempotency_key, context)

    def commit_prepared(self, command: PreparedMutation) -> WriteReceipt:
        if command.scope != self.scope:
            raise InvalidInput("prepared scope differs from bound scope")
        return self.repository.commit_prepared(command)

    def _check_secrets_input(self, item: MemoryInput) -> None:
        if not self.secret_scan:
            return
        assert_no_secrets({
            "content": item.content,
            "source_uri": item.source_uri,
            "snapshot": item.snapshot,
            "tags": item.tags,
        })

    def _check_secrets_patch(self, patch: MemoryPatch) -> None:
        if not self.secret_scan:
            return
        fields: dict[str, str | tuple[str, ...] | None] = {}
        if patch.content is not UNSET:
            fields["content"] = patch.content  # type: ignore[assignment]
        if patch.source_uri is not UNSET:
            fields["source_uri"] = patch.source_uri  # type: ignore[assignment]
        if patch.snapshot is not UNSET:
            fields["snapshot"] = patch.snapshot  # type: ignore[assignment]
        if patch.tags is not UNSET:
            fields["tags"] = patch.tags  # type: ignore[assignment]
        if fields:
            assert_no_secrets(fields)

    def record(self, input: MemoryInput, idempotency_key: str) -> WriteReceipt:
        command = self.prepare_record(input, idempotency_key)
        return command.replay or self.repository.record(self.scope, input, command.key, command.digest,
                                                        command.references, command.digest_version)

    def revise(self, memory_id: str, expected_revision_id: str, input: MemoryInput, idempotency_key: str) -> WriteReceipt:
        command = self.prepare_revise(memory_id, expected_revision_id, input, idempotency_key)
        return command.replay or self.repository.revise(self.scope, memory_id, expected_revision_id, input,
                                                        command.key, command.digest, command.references,
                                                        command.digest_version)

    def revise_patch(
        self,
        memory_id: str,
        expected_revision_id: str,
        patch: MemoryPatch,
        idempotency_key: str,
    ) -> WriteReceipt:
        """Revise only the fields supplied in ``patch``, preserving G1 replay and G2 lock isolation."""
        if not isinstance(patch, MemoryPatch):
            raise InvalidInput("patch must be a MemoryPatch")
        self._check_secrets_patch(patch)
        key = self._key(idempotency_key)
        memory_id = self._identifier(memory_id, "memory_id")
        expected_revision_id = self._identifier(expected_revision_id, "expected_revision_id")
        digest = self._digest_v3_patch(memory_id, expected_revision_id, patch)
        # Check receipt FIRST so retries after a later revision replay immediately without git or revision conflict.
        if receipt := self.repository.receipt(self.scope, key, digest):
            return receipt
        verified: tuple[VerifiedReference, ...] = ()
        if patch.references is not UNSET and patch.references:
            verified = self._verify(patch.references)  # type: ignore[arg-type]
        return self.repository.revise_patch(
            self.scope, memory_id, expected_revision_id, patch, key, digest, verified, PATCH_DIGEST_VERSION
        )

    def forget(self, memory_id: str, expected_revision_id: str, idempotency_key: str) -> WriteReceipt:
        command = self.prepare_forget(memory_id, expected_revision_id, idempotency_key)
        return self.repository.forget(self.scope, memory_id, expected_revision_id, command.key, command.digest)

    def purge(
        self,
        *,
        memory_id: str | None = None,
        all_forgotten: bool = False,
        vacuum: bool = True,
    ) -> PurgeReport:
        """Owner-only physical erasure of a memory or all tombstoned memories."""
        if (memory_id is not None) == all_forgotten:
            raise InvalidInput("specify either memory_id or all_forgotten=True")
        if memory_id is not None:
            memory_id = self._identifier(memory_id, "memory_id")
        return self.repository.purge(self.scope, memory_id=memory_id, all_forgotten=all_forgotten, vacuum=vacuum)

    def assess_staleness(self, references: tuple[VerifiedReference, ...]) -> StalenessStatus:
        """Advisory check of recorded references against bound-repo HEAD; fails open to ``unchecked``."""
        if not references or self.binding is None or self.verifier is None:
            return "unchecked"
        bound_refs = tuple(ref for ref in references if ref.repository_id == self.binding.repository_id)
        if not bound_refs:
            return "unchecked"
        check_paths_at_head = getattr(self.verifier, "check_paths_at_head", None)
        if check_paths_at_head is None:
            return "unchecked"
        try:
            checked = check_paths_at_head([ref.path for ref in bound_refs])
        except (NexusError, OSError):
            return "unchecked"
        if checked is None:
            return "unchecked"
        _, entries_by_path = checked
        for ref in bound_refs:
            if entries_by_path.get(ref.path) is None:
                return "missing"
        for ref in bound_refs:
            entry = entries_by_path[ref.path]
            assert entry is not None
            if (
                entry.path != ref.path
                or entry.entry_type != ref.entry_type
                or entry.mode not in SUPPORTED_MODES
                or entry.object_oid != ref.object_oid
            ):
                return "stale"
        return "current"

    def get(self, memory_id: str, revision_id: str | None = None) -> MemoryView:
        memory_id = self._identifier(memory_id, "memory_id")
        if revision_id is not None:
            revision_id = self._identifier(revision_id, "revision_id")
        view = self.repository.get(self.scope, memory_id, revision_id)
        return replace(view, staleness=self.assess_staleness(view.references))

    def compare_at_head(self, memory_id: str, revision_id: str, reference_ordinal: int) -> HeadComparison:
        revision = self.get(memory_id, self._identifier(revision_id, "revision_id"))
        if type(reference_ordinal) is not int or reference_ordinal < 0:
            raise InvalidInput("reference_ordinal must be a nonnegative integer")
        unavailable = HeadComparison("Cannot check")
        if reference_ordinal >= len(revision.references):
            return unavailable  # Neither source_uri nor snapshot is a verified reference.
        ref = revision.references[reference_ordinal]
        if (self.binding is None or self.verifier is None or ref.repository_id != self.binding.repository_id
                or ref.entry_type != "blob" or ref.mode not in SUPPORTED_MODES):
            return unavailable
        try:
            self.verifier.check_identity()
            head = self._resolve_one("HEAD")
            entries = self.verifier.tree_entries(head, ref.path)
            if not entries:
                result = HeadComparison("Missing at HEAD", ref.commit_oid, head)
            elif len(entries) == 1 and entries[0].path == ref.path:
                entry = entries[0]
                self.verifier.check_entry_object(entry)
                # Symlinks are blobs too. Ignore executable bits, not the file kind.
                matches = (entry.entry_type == ref.entry_type and entry.mode in SUPPORTED_MODES
                           and entry.object_oid == ref.object_oid)
                result = HeadComparison("Matches at HEAD" if matches else "Changed at HEAD", ref.commit_oid, head)
            else:
                return unavailable  # Unexpected output is not evidence of absence.
            self.verifier.check_identity()
        except NexusError:
            return unavailable
        return result

    def search(self, query: SearchQuery) -> SearchPage:
        """Reference filters are answered from recorded evidence; nothing here reads a repository.

        The two checks that need the binding live here rather than in the domain, which holds
        no binding, or in storage, which is handed an already-resolved identity. Both run
        **before** the cursor is looked at: an unbound process asking for ``"bound"`` has a
        binding problem, and ``cursor_expired`` would name the wrong one.
        """
        if not isinstance(query, SearchQuery):
            raise InvalidInput("query must be a SearchQuery")
        return self.repository.search(self.scope, query, self._filter_repository_id(query))

    def _filter_repository_id(self, query: SearchQuery) -> str | None:
        """Resolve ``repository: "bound"``, and apply the checks that need the binding.

        A binding without git is still a binding: ``binding`` and ``verifier`` are independent,
        ``--repo`` binds from an already-registered checkout token with ``git=None``, and B2b §1
        forbids the read path from depending on git at all. So repository_unbound turns on the
        binding alone, never on whether verification is available.
        """
        if query.repository != REPOSITORY_BOUND:
            return None
        if self.binding is None:
            raise RepositoryUnbound("no repository is bound to this server")
        # The width check is scoped to "bound" and applies nowhere else. Under "any" the filter
        # reads evidence that may span repositories of different object_format, and checking a
        # caller's value against *this process's* binding would hide sha256 evidence recorded in
        # the same scope. A mixed list is rejected whole here rather than silently reduced to
        # the values that happen to fit, which would answer a query the caller did not send.
        width = OBJECT_FORMATS[self.binding.object_format]
        if any(len(commit) != width for commit in query.reference_commits or ()):
            raise InvalidReference("reference commit width does not match the bound repository's object format")
        return self.binding.repository_id

    def search_history(self, query: SearchQuery) -> tuple[RevisionHit, ...]:
        """Candidate generation over non-head revisions.

        Returns nothing unless the repository was opened with a history index profile.
        Every hit carries the revision that matched and the live head it resolves to;
        ineligible memories are filtered inside the query, not afterwards, so a filtered
        row never occupies one of the caller's hit slots.
        """
        if not isinstance(query, SearchQuery):
            raise InvalidInput("query must be a SearchQuery")
        return self.repository.search_history(self.scope, query)

    def history(self, memory_id: str, limit: int = 20, cursor: str | None = None) -> HistoryPage:
        memory_id = self._identifier(memory_id, "memory_id")
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 100:
            raise InvalidInput("limit must be between 1 and 100")
        if cursor is not None:
            cursor = self._identifier(cursor, "cursor")
        return self.repository.history(self.scope, memory_id, limit, cursor)

    def spaces(self) -> tuple[SpaceSummary, ...]:
        return self.repository.spaces(self.scope)

    def status(self) -> StoreStatus:
        stored = self.repository.status(self.scope)
        return replace(
            stored,
            repository_id=self.binding.repository_id if self.binding is not None else None,
            verification="available" if self.binding is not None and self.verifier is not None else "unavailable",
        )
