from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Protocol

from nexus_memory.domain.models import (
    DIGEST_VERSION,
    HistoryPage,
    RevisionHit,
    MemoryInput,
    MemoryPatch,
    MemoryView,
    PATCH_DIGEST_VERSION,
    PurgeReport,
    RepositoryBinding,
    Scope,
    SearchPage,
    SearchQuery,
    SpaceSummary,
    StoreStatus,
    VerifiedReference,
    WriteReceipt,
)


@dataclass(slots=True)
class WriteObservation:
    """Request-local receipt disposition, separate from the immutable public receipt."""

    replayed: bool | None = None


# A worker thread inherits the request context, including this observation object.
write_observation: ContextVar[WriteObservation | None] = ContextVar("write_observation", default=None)


@contextmanager
def observe_write() -> Iterator[WriteObservation]:
    observation = WriteObservation()
    token = write_observation.set(observation)
    try:
        yield observation
    finally:
        write_observation.reset(token)


class MemoryRepository(Protocol):
    def record(self, scope: Scope, item: MemoryInput, key: str, digest: str,
               references: tuple[VerifiedReference, ...] = (), digest_version: int = DIGEST_VERSION) -> WriteReceipt: ...
    def revise(self, scope: Scope, memory_id: str, expected_revision_id: str, item: MemoryInput, key: str, digest: str,
               references: tuple[VerifiedReference, ...] = (), digest_version: int = DIGEST_VERSION) -> WriteReceipt: ...
    def revise_patch(self, scope: Scope, memory_id: str, expected_revision_id: str, patch: MemoryPatch, key: str, digest: str,
                     references: tuple[VerifiedReference, ...] = (), digest_version: int = PATCH_DIGEST_VERSION) -> WriteReceipt: ...
    def forget(self, scope: Scope, memory_id: str, expected_revision_id: str, key: str, digest: str) -> WriteReceipt: ...
    def purge(
        self,
        scope: Scope,
        *,
        memory_id: str | None = None,
        all_forgotten: bool = False,
        vacuum: bool = True,
    ) -> PurgeReport: ...
    def receipt(self, scope: Scope, key: str, digest: str) -> WriteReceipt | None: ...
    def get(self, scope: Scope, memory_id: str, revision_id: str | None = None) -> MemoryView: ...
    def search(self, scope: Scope, query: SearchQuery, repository_id: str | None = None) -> SearchPage: ...
    def search_history(self, scope: Scope, query: SearchQuery) -> tuple[RevisionHit, ...]: ...
    def history(self, scope: Scope, memory_id: str, limit: int, cursor: str | None = None) -> HistoryPage: ...
    def status(self, scope: Scope) -> StoreStatus: ...
    def spaces(self, scope: Scope) -> tuple[SpaceSummary, ...]: ...
    def bind_checkout(self, scope: Scope, token: str, locator: str | None, object_format: str,
                      repository_id: str | None = None) -> RepositoryBinding: ...
    def checkout_binding(self, scope: Scope, token: str) -> RepositoryBinding | None: ...
