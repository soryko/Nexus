from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from .errors import InvalidInput, InvalidReference

KINDS = frozenset({"observation", "decision", "constraint", "procedure", "failure"})

# Version of the canonical request-digest format. A request carrying only milestone A's
# fields must keep producing a version-1 digest, so old idempotency keys still replay.
DIGEST_VERSION = 1
# Version of the digest used by a request that carries references. A different function
# computes it; the frozen version-1 function is never edited.
REFERENCE_DIGEST_VERSION = 2
# Version of the digest used by patch-style revise requests.
PATCH_DIGEST_VERSION = 3

StalenessStatus = Literal["current", "stale", "missing", "unchecked"]


class _UnsetType:
    """Sentinel distinguishing omitted patch fields from explicit None/empty values."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "UNSET"


UNSET = _UnsetType()
TAG = re.compile(r"[a-z0-9][a-z0-9._/-]{0,63}\Z")
# A space is a project-local topic bucket that the agent names and creates itself. It is stored
# as one ordinary tag, so it needs no schema change, revise carries it like any other tag, and
# it never crosses the namespace boundary. Prefix plus the longest slug is exactly TAG's limit.
SPACE_PREFIX = "space/"
SPACE = re.compile(r"[a-z0-9][a-z0-9._-]{0,57}\Z")

# Object formats git can report, with the OID width each one produces. Recorded at bind,
# never assumed: a fixed 40-hex rule would reject every SHA-256 repository.
OBJECT_FORMATS = {"sha1": 40, "sha256": 64}
MAX_REFERENCES = 8
HEX = re.compile(r"[0-9a-f]+\Z")
# What a verified reference establishes, and what it does not. Fixed for B2a.
EVIDENCE = ("commit_resolved", "path_resolved", "content_unverified")
SUPPORTED_MODES = frozenset({"100644", "100755"})


def _valid_utf8(value: object, field: str, maximum: int | None = None) -> str:
    if not isinstance(value, str):
        raise InvalidInput(f"{field} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise InvalidInput(f"{field} must be valid UTF-8") from error
    if maximum is not None and len(value) > maximum:
        raise InvalidInput(f"{field} is too long")
    return value


@dataclass(frozen=True, slots=True)
class Scope:
    namespace: str
    actor: str = "local"

    def __post_init__(self) -> None:
        if not isinstance(self.namespace, str) or not isinstance(self.actor, str) or not self.namespace or not self.actor:
            raise InvalidInput("scope components must be nonempty")
        _valid_utf8(self.namespace, "namespace")
        _valid_utf8(self.actor, "actor")


def validate_reference_path(path: object) -> str:
    """Repository-relative path rules, applied before git ever sees the value.

    Git's own rejection messages disclose the checkout location and on-disk existence,
    so every unsafe shape is refused here with a message that names nothing.
    """
    if not isinstance(path, str) or not path:
        raise InvalidReference("reference path must be a nonempty string")
    try:
        encoded = path.encode("utf-8")
    except UnicodeEncodeError as error:
        raise InvalidReference("reference path must be valid UTF-8") from error
    if len(encoded) > 1024:
        raise InvalidReference("reference path is too long")
    if "\x00" in path:
        raise InvalidReference("reference path must not contain NUL")
    if path.startswith("/") or path.endswith("/"):
        raise InvalidReference("reference path must be repository-relative, without a leading or trailing slash")
    segments = path.split("/")
    if any(segment == "" for segment in segments):
        raise InvalidReference("reference path must not contain an empty segment")
    if any(segment in (".", "..") for segment in segments):
        raise InvalidReference("reference path must not contain . or .. segments")
    return path


def validate_commit_spec(spec: object) -> str:
    """A commit spec is an OID or a ref name; anything else is refused before git runs."""
    if not isinstance(spec, str) or not spec:
        raise InvalidReference("commit must be a nonempty string")
    try:
        encoded = spec.encode("utf-8")
    except UnicodeEncodeError as error:
        raise InvalidReference("commit must be valid UTF-8") from error
    if len(encoded) > 256:
        raise InvalidReference("commit spec is too long")
    if spec.startswith("-") or any(character.isspace() or ord(character) < 32 or ord(character) == 127 for character in spec):
        raise InvalidReference("commit spec contains characters that are not part of an OID or ref name")
    return spec


@dataclass(frozen=True, slots=True)
class ReferenceInput:
    """Caller-supplied reference: a repository-relative path at an optional commit spec.

    An absent commit means the bound repository's ``HEAD`` at verification time. The value
    is caller input and is what the request digest covers; resolved OIDs never enter it.
    """

    path: str
    commit: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", validate_reference_path(self.path))
        if self.commit is not None:
            object.__setattr__(self, "commit", validate_commit_spec(self.commit))

    @property
    def effective_spec(self) -> str:
        return self.commit if self.commit is not None else "HEAD"


def _normalized_references(values: object) -> tuple[ReferenceInput, ...]:
    try:
        items = tuple(values)  # type: ignore[arg-type]
    except TypeError as error:
        raise InvalidReference("references must be a sequence") from error
    if any(not isinstance(item, ReferenceInput) for item in items):
        raise InvalidReference("references must be reference inputs")
    normalized = tuple(sorted(set(items), key=lambda item: (item.commit is not None, item.commit or "", item.path)))
    if len(normalized) > MAX_REFERENCES:
        raise InvalidReference(f"at most {MAX_REFERENCES} references per revision")
    return normalized


@dataclass(frozen=True, slots=True)
class TreeEntry:
    """One record of ``ls-tree -z`` output, exactly as returned and not yet accepted."""

    mode: str
    entry_type: str
    object_oid: str
    path: str


@dataclass(frozen=True, slots=True)
class VerifiedReference:
    """Evidence about one path in one commit, recorded at the moment it was checked.

    It says the commit object existed in the bound repository, and that the path existed
    in that commit's tree with that object OID and entry type. It says nothing about the
    working tree, about currency, or about whether the memory's prose is true.
    """

    repository_id: str
    commit_oid: str
    path: str
    object_oid: str
    entry_type: str
    mode: str
    checked_at: str
    evidence: tuple[str, ...] = EVIDENCE


@dataclass(frozen=True, slots=True)
class HeadComparison:
    outcome: Literal["Matches at HEAD", "Changed at HEAD", "Missing at HEAD", "Cannot check"]
    reference_commit_oid: str | None = None
    head_commit_oid: str | None = None
    note: str = "excludes working tree and index"


@dataclass(frozen=True, slots=True)
class RepositoryBinding:
    """The persisted identity a server process is bound to. Never selectable by a tool call."""

    repository_id: str
    object_format: str
    locator: str | None


def _valid_content(content: object) -> str:
    try:
        content_size = len(content.encode("utf-8")) if isinstance(content, str) else 0
    except UnicodeEncodeError as error:
        raise InvalidInput("content must be valid UTF-8") from error
    if not isinstance(content, str) or not content or content_size > 65536:
        raise InvalidInput("content must be nonempty and at most 65536 UTF-8 bytes")
    return content


@dataclass(frozen=True, slots=True)
class MemoryInput:
    content: str
    kind: str = "observation"
    tags: tuple[str, ...] = ()
    source_uri: str | None = None
    snapshot: str | None = None
    references: tuple[ReferenceInput, ...] = ()

    def __post_init__(self) -> None:
        _valid_content(self.content)
        if self.kind not in KINDS:
            raise InvalidInput("unsupported memory kind")
        normalized = _normalized_tags(self.tags, "tags")
        # No space rule here: tags valid before spaces existed (space/auth/api, two space/ tags)
        # must stay valid, or an identical retry and a tag-preserving revise of a stored record
        # would fail. One space per memory is enforced by the space argument (with_space); a tag
        # that is not a well-formed space tag is an ordinary tag.
        if self.source_uri is not None:
            _valid_utf8(self.source_uri, "source_uri", 2048)
        if self.snapshot is not None:
            _valid_utf8(self.snapshot, "snapshot", 256)
        object.__setattr__(self, "tags", normalized)
        object.__setattr__(self, "references", _normalized_references(self.references))


@dataclass(frozen=True, slots=True)
class MemoryPatch:
    """Partial update for ``revise_patch``. Omitted fields remain ``UNSET``."""

    content: str | _UnsetType = UNSET
    kind: str | _UnsetType = UNSET
    tags: tuple[str, ...] | _UnsetType = UNSET
    source_uri: str | None | _UnsetType = UNSET
    snapshot: str | None | _UnsetType = UNSET
    references: tuple[ReferenceInput, ...] | _UnsetType = UNSET
    space: str | None | _UnsetType = UNSET

    def __post_init__(self) -> None:
        if (
            self.content is UNSET
            and self.kind is UNSET
            and self.tags is UNSET
            and self.source_uri is UNSET
            and self.snapshot is UNSET
            and self.references is UNSET
            and self.space is UNSET
        ):
            raise InvalidInput("revise requires at least one field to change")
        if self.content is not UNSET:
            _valid_content(self.content)
        if self.kind is not UNSET and self.kind not in KINDS:
            raise InvalidInput("unsupported memory kind")
        if self.tags is not UNSET:
            object.__setattr__(self, "tags", _normalized_tags(self.tags, "tags"))
        if self.source_uri is not UNSET and self.source_uri is not None:
            _valid_utf8(self.source_uri, "source_uri", 2048)
        if self.snapshot is not UNSET and self.snapshot is not None:
            _valid_utf8(self.snapshot, "snapshot", 256)
        if self.references is not UNSET:
            object.__setattr__(self, "references", _normalized_references(self.references))
        if self.space is not UNSET and self.space is not None:
            object.__setattr__(self, "space", space_tag(self.space)[len(SPACE_PREFIX):])


@dataclass(frozen=True, slots=True)
class WriteReceipt:
    memory_id: str
    revision_id: str
    operation_id: str
    durable_seq: int
    operation: str


@dataclass(frozen=True, slots=True)
class MemoryView:
    memory_id: str
    revision_id: str
    parent_revision_id: str | None
    content: str
    kind: str
    tags: tuple[str, ...]
    source_uri: str | None
    snapshot: str | None
    created_at: str
    current_revision_id: str
    references: tuple[VerifiedReference, ...] = ()
    staleness: StalenessStatus = "unchecked"


@dataclass(frozen=True, slots=True)
class StoreStatus:
    durable_storage: str
    exact_retrieval: str
    lexical_index: str
    derived_indexes: str
    schema_version: int
    sqlite_version: str
    active_memories: int
    forgotten_memories: int
    revisions: int
    pending_outbox: int
    latest_durable_seq: int
    repository_id: str | None = None
    verification: str = "unavailable"


def space_tag(space: object) -> str:
    """The tag for a space name, normalized the way tags are."""
    if not isinstance(space, str):
        raise InvalidInput("space must be a string")
    name = space.strip().lower()
    if not SPACE.fullmatch(name):
        raise InvalidInput("space must be a slug of lowercase letters, digits, '.', '_' or '-', at most 58 characters")
    return SPACE_PREFIX + name


def _space_name(tag: object) -> str | None:
    """The space a tag files a memory in, or None when it is not a well-formed space tag."""
    if not isinstance(tag, str):
        return None
    normalized = tag.strip().lower()
    if not normalized.startswith(SPACE_PREFIX):
        return None
    name = normalized[len(SPACE_PREFIX):]
    return name if SPACE.fullmatch(name) else None


def without_space(tags: tuple[str, ...]) -> tuple[str, ...]:
    """Tags with any well-formed space tag removed; ordinary and legacy tags stay."""
    return tuple(t for t in tags if _space_name(t) is None)


def with_space(tags: tuple[str, ...], space: str | None) -> tuple[str, ...]:
    """Tags with the given space replacing any space already present; unchanged when space is None.

    Only well-formed space tags are replaced. Anything else under the prefix (space/auth/api,
    written before spaces existed) is an ordinary tag and is kept.
    """
    if space is None:
        return tuple(tags)
    return (*without_space(tags), space_tag(space))


def spaces_of(tags: tuple[str, ...]) -> tuple[str, ...]:
    """Every space the tags file a memory in, in tag order. More than one only for tags written directly."""
    return tuple(name for name in map(_space_name, tags) if name is not None)


def space_of(tags: tuple[str, ...]) -> str | None:
    """The first space the tags file a memory in, or None."""
    found = spaces_of(tags)
    return found[0] if found else None


@dataclass(frozen=True, slots=True)
class SpaceSummary:
    """One space in the bound scope: live (unforgotten) memories filed in it and the newest write."""
    space: str
    memories: int
    last_updated: str


REPOSITORY_ANY = "any"
REPOSITORY_BOUND = "bound"
# A filter is a set of alternatives asked of the whole corpus, not the reference set of
# one revision, so this is deliberately not MAX_REFERENCES. It bounds the generated
# predicate; see B2b §3.
MAX_REFERENCE_FILTER_VALUES = 32
REFERENCE_OID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")


def _normalized_repository(value: object) -> str:
    """"any", "bound" or None. None means absent, which is identical to "any"."""
    if value is None:
        return REPOSITORY_ANY
    if value in (REPOSITORY_ANY, REPOSITORY_BOUND):
        return value  # type: ignore[return-value]
    raise InvalidReference('repository must be "any" or "bound"')


def _normalized_reference_filter(values: object, field: str) -> tuple[str, ...]:
    if values is None:
        return ()
    if isinstance(values, str):  # a bare string is 32 one-character alternatives otherwise
        raise InvalidReference(f"{field} must be a sequence of strings")
    try:
        items = tuple(values)  # type: ignore[arg-type]
    except TypeError as error:
        raise InvalidReference(f"{field} must be a sequence of strings") from error
    if len(items) > MAX_REFERENCE_FILTER_VALUES:
        raise InvalidReference(f"at most {MAX_REFERENCE_FILTER_VALUES} values in {field}")
    return items


def _normalized_reference_paths(values: object) -> tuple[str, ...]:
    items = _normalized_reference_filter(values, "reference_paths")
    return tuple(sorted({validate_reference_path(item) for item in items}))


def _normalized_reference_commits(values: object) -> tuple[str, ...]:
    """Stored object ids, never revision specs.

    Resolving a spec needs git, on a read path B2b §1 forbids from spawning it, so the
    shape is fixed here: 40 or 64 lowercase hex. The *format* check against a bound
    repository's object_format is the service's, because only it holds the binding.
    """
    items = _normalized_reference_filter(values, "reference_commits")
    for item in items:
        if not isinstance(item, str):
            raise InvalidReference("reference_commits must be strings")
        if not REFERENCE_OID.fullmatch(item):
            raise InvalidReference("reference commit must be a 40 or 64 character lowercase hex object id")
    return tuple(sorted(set(items)))


def _normalized_tags(values: object, field: str) -> tuple[str, ...]:
    try:
        normalized = tuple(sorted({tag.strip().lower() for tag in values}))  # type: ignore[union-attr]
    except (TypeError, AttributeError) as error:
        raise InvalidInput(f"{field} must be strings") from error
    if len(normalized) > 16 or any(not TAG.fullmatch(tag) for tag in normalized):
        raise InvalidInput(f"invalid {field}")
    return normalized


@dataclass(frozen=True, slots=True)
class SearchQuery:
    query: str | None = None
    advanced: bool = False
    tags_all: tuple[str, ...] = ()
    tags_any: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    limit: int = 20
    cursor: str | None = None
    # B2b reference filters. All four accept an explicit None meaning "no restriction",
    # which tags_all, tags_any and kinds deliberately do not — see B2b §3. They are
    # predicates over recorded evidence: none of them binds, selects or reads a repository.
    repository: str | None = REPOSITORY_ANY
    reference_paths: tuple[str, ...] | None = ()
    reference_path_prefix: str | None = None
    reference_commits: tuple[str, ...] | None = ()

    def __post_init__(self) -> None:
        if self.query is not None:
            _valid_utf8(self.query, "query", 1024)
        if not isinstance(self.advanced, bool):
            raise InvalidInput("advanced must be a boolean")
        object.__setattr__(self, "tags_all", _normalized_tags(self.tags_all, "tags_all"))
        object.__setattr__(self, "tags_any", _normalized_tags(self.tags_any, "tags_any"))
        object.__setattr__(self, "repository", _normalized_repository(self.repository))
        object.__setattr__(self, "reference_paths", _normalized_reference_paths(self.reference_paths))
        object.__setattr__(self, "reference_commits", _normalized_reference_commits(self.reference_commits))
        if self.reference_path_prefix is not None:
            # validate_reference_path already refuses the empty string, which is why B2b §8
            # can name `reference_path_prefix: ""` as invalid_reference without a second rule.
            object.__setattr__(self, "reference_path_prefix", validate_reference_path(self.reference_path_prefix))
        try:
            kinds = tuple(sorted(set(self.kinds)))
        except TypeError as error:
            raise InvalidInput("kinds must be strings") from error
        if any(kind not in KINDS for kind in kinds):
            raise InvalidInput("unsupported memory kind")
        object.__setattr__(self, "kinds", kinds)
        if not isinstance(self.limit, int) or isinstance(self.limit, bool) or not 1 <= self.limit <= 100:
            raise InvalidInput("limit must be between 1 and 100")
        if self.cursor is not None:
            _valid_utf8(self.cursor, "cursor", 4096)


@dataclass(frozen=True, slots=True)
class SearchHit:
    memory_id: str
    revision_id: str
    kind: str
    tags: tuple[str, ...]
    created_at: str
    excerpt: str
    lexical_rank: float | None
    match_reasons: tuple[str, ...]
    has_earlier_revisions: bool
    references: tuple[VerifiedReference, ...] = ()


@dataclass(frozen=True, slots=True)
class SearchPage:
    hits: tuple[SearchHit, ...]
    cursor: str | None
    generation: int


@dataclass(frozen=True, slots=True)
class RevisionHit:
    """A match on a superseded revision, carried with the head it belongs to.

    Provenance is not decoration here: a match on superseded text presented as a current
    answer is worse than no match at all, so the revision that matched and the live head
    it resolves to travel together and neither is optional.
    """

    memory_id: str
    revision_id: str
    current_revision_id: str
    kind: str
    tags: tuple[str, ...]
    created_at: str
    excerpt: str
    lexical_rank: float | None


@dataclass(frozen=True, slots=True)
class RevisionEntry:
    revision_id: str
    parent_revision_id: str | None
    kind: str
    created_at: str
    is_current: bool


@dataclass(frozen=True, slots=True)
class HistoryPage:
    memory_id: str
    entries: tuple[RevisionEntry, ...]
    cursor: str | None


@dataclass(frozen=True, slots=True)
class PurgeReport:
    purged_memories: int
    purged_revisions: int
    purged_blobs: int
    purged_references: int
    purged_receipts: int
    purged_outbox: int
    vacuumed: bool
