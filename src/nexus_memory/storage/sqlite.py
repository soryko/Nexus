from __future__ import annotations

import base64
import binascii
import hashlib
import json
import math
import os
import sqlite3
import time
import unicodedata
import uuid
from urllib.parse import quote
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
import re
from typing import Iterator

from nexus_memory.lexical import is_code_shaped as _is_code_shaped
from nexus_memory.domain.errors import (
    CursorExpired,
    IdempotencyConflict,
    InvalidInput,
    InvalidQuery,
    MemoryNotFound,
    NexusError,
    RepositoryMismatch,
    RevisionConflict,
    StorageIntegrityError,
    UnsupportedRuntime,
    UnsupportedSchema,
)
from nexus_memory.domain.models import (
    REPOSITORY_BOUND,
    DIGEST_VERSION,
    HistoryPage,
    RevisionHit,
    MemoryInput,
    MemoryPatch,
    MemoryView,
    PATCH_DIGEST_VERSION,
    PurgeReport,
    RepositoryBinding,
    RevisionEntry,
    Scope,
    SearchHit,
    SearchPage,
    SearchQuery,
    SpaceSummary,
    StoreStatus,
    UNSET,
    VerifiedReference,
    WriteReceipt,
    spaces_of,
    with_space,
    without_space,
)

from nexus_memory.spaces.migration import inventory_partitions

from nexus_memory.domain.spaces import OperationRef
from .repository import EXACT_COMMAND_VERSION, PreparedMutation, write_observation


_MARKS_AND_PRIVATE_USE = frozenset(("Mn", "Mc", "Me", "Co"))
_SEPARATORS = ("_", "/", "\\", ".")
_CAMEL = re.compile(r"[a-z0-9][A-Z]")
_ALNUM_MIX = re.compile(r"(?:[A-Za-z][0-9])|(?:[0-9][A-Za-z])")


def _is_code_shaped(chunk: str) -> bool:
    """Whether a whitespace-delimited chunk looks like an identifier, path or symbol.

    Used only by the ``split`` search profile, to keep a stemmer away from text where
    stemming is wrong. The test is deliberately syntactic and local: a chunk qualifies
    if a separator sits between alphanumerics (``transcode_worker.py``, ``/v3/assets``),
    if it is camelCase, or if letters and digits are adjacent (``mux2``, ``h264``).
    Trailing sentence punctuation is stripped first so that an ordinary word ending a
    sentence is not mistaken for a dotted name.
    """
    chunk = chunk.strip("`'\"(),;:!?“”‘’")
    chunk = chunk.rstrip(".")
    if not chunk or not any(character.isalnum() for character in chunk):
        return False
    for separator in _SEPARATORS:
        position = chunk.find(separator)
        while position != -1:
            before = chunk[position - 1] if position > 0 else ""
            after = chunk[position + 1] if position + 1 < len(chunk) else ""
            if before.isalnum() and after.isalnum():
                return True
            position = chunk.find(separator, position + 1)
    return bool(_CAMEL.search(chunk) or _ALNUM_MIX.search(chunk))


def _prose_text(text: str) -> str:
    """The subset of a body that the ``split`` profile allows a stemmer to see."""
    return " ".join(chunk for chunk in text.split() if not _is_code_shaped(chunk))


#: What ``sqlite3`` will bind as an integer: SQLite stores them as signed 64-bit, and a
#: wider one raises ``OverflowError`` -- not a ``NexusError``, so not an answer any caller
#: can act on. A cursor's ``seq`` binds as it arrives and carries the full range; its
#: ``rank`` is bound negated on the browse page, so it is admitted only if ``-rank`` fits
#: too, which is the symmetric bound ``_cursor_position`` applies.
_SQLITE_INTEGER_MIN = -2 ** 63
_SQLITE_INTEGER_MAX = 2 ** 63 - 1


class _SnapshotConnection:
    """One connection shared by every read made inside ``read_snapshot``.

    The core read methods each open a connection, ``BEGIN`` and commit. Inside a snapshot
    those calls are absorbed so that they all see the same committed state, and the
    connection is released only when the snapshot ends.
    """

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def execute(self, sql, *arguments):
        if sql.strip().upper() == "BEGIN":
            return self._connection.execute("SELECT 1")
        return self._connection.execute(sql, *arguments)

    def commit(self) -> None:
        pass

    def rollback(self) -> None:
        pass

    def close(self) -> None:
        pass

    def __getattr__(self, name):
        return getattr(self._connection, name)


class SQLiteRepository:
    SCHEMA_VERSION = 4  # Legacy constructor and read-only viewer contract.
    OWNER_SCHEMA_VERSION = 5
    _target_schema_version = SCHEMA_VERSION
    MINIMUM_SQLITE = (3, 51, 3)
    EXCERPT_LIMIT = 240
    SEARCH_PROFILES = ("exact", "stem", "dual", "split")
    HISTORY_PROFILES = ("none", "all", "window3")
    HISTORY_WINDOW = 3          # superseded revisions kept per memory under ``window3``
    REFERENCE_COLUMNS = "repository_id,commit_oid,path,object_oid,entry_type,mode,checked_at"

    def __init__(self, path: str | Path, index_profile: str = "exact",
                 history_profile: str = "none", *, owner_schema5: bool = False, owner_schema6: bool = False,
                 configured_scope: Scope | None = None) -> None:
        """``index_profile`` selects how bodies are tokenised for search.

        ``exact`` is the shipped behaviour and the default; the other three exist so a
        stemming change can be measured against it on development data before anything
        is promoted. The profile is a property of the database, not of a call: it is
        recorded in ``search_profile`` and the auxiliary indexes are rebuilt when the
        requested profile differs from the stored one.

        ``history_profile`` selects whether superseded revisions generate candidates at
        all, and how many of them are indexed. ``none`` is the shipped behaviour and the
        default: no historical index exists, nothing maintains one, and it costs nothing.
        ``all`` indexes every superseded revision; ``window3`` keeps only the three most
        recent per memory. Like the search profile it is a property of the database, and
        a change to it drops and rebuilds the structure rather than altering it.

        Only an owner/broker preparing or reopening a v2 store should set
        ``owner_schema5=True``. Ordinary opens stop at schema 4 and refuse v2.
        """
        if type(owner_schema5) is not bool:
            raise ValueError("owner_schema5 must be a boolean")
        if type(owner_schema6) is not bool or (owner_schema5 and owner_schema6):
            raise ValueError("select one explicit owner schema")
        if configured_scope is not None and not (owner_schema5 or owner_schema6):
            raise ValueError("configured_scope requires owner_schema5=True")
        if owner_schema6:
            self._target_schema_version = 6
        elif owner_schema5:
            self._target_schema_version = self.OWNER_SCHEMA_VERSION
        if sqlite3.sqlite_version_info < self.MINIMUM_SQLITE:
            raise UnsupportedRuntime("SQLite 3.51.3 or newer is required")
        if index_profile not in self.SEARCH_PROFILES:
            raise UnsupportedRuntime(f"unknown search index profile: {index_profile}")
        if history_profile not in self.HISTORY_PROFILES:
            raise UnsupportedRuntime(f"unknown history index profile: {history_profile}")
        self.path = str(path)
        self.index_profile = index_profile
        self.history_profile = history_profile
        self._configured_scope = configured_scope
        self._migrate()

    #: Set only by ``open_readonly``. A read-only instance never migrates, repairs or
    #: rebuilds anything, and every connection it makes refuses writes.
    _read_only = False

    @classmethod
    def open_readonly(cls, path: str | Path) -> "SQLiteRepository":
        """Open an existing, current-schema store for reading and nothing else.

        The constructor migrates and may rebuild the search structures, which a viewer
        must never do. This keeps the runtime-floor check and adopts the profiles the
        database already carries, without creating the optional history-profile table.
        A store at any other schema version, including a retired one, is refused.
        """
        if sqlite3.sqlite_version_info < cls.MINIMUM_SQLITE:
            raise UnsupportedRuntime("SQLite 3.51.3 or newer is required")
        repository = cls.__new__(cls)
        repository.path = str(path)
        repository._read_only = True
        repository.index_profile = "exact"
        repository.history_profile = "none"
        connection = repository._connect()
        try:
            repository.index_profile = connection.execute(
                "SELECT profile FROM search_profile WHERE id=1").fetchone()[0]
            if connection.execute(
                    "SELECT count(*) FROM sqlite_master WHERE name='history_profile'").fetchone()[0]:
                repository.history_profile = connection.execute(
                    "SELECT profile FROM history_profile WHERE id=1").fetchone()[0]
            repository._require_recency_repaired(connection)
        except (sqlite3.Error, TypeError) as error:
            raise UnsupportedSchema("database schema is not supported for read-only access") from error
        finally:
            connection.close()
        return repository

    @staticmethod
    def _recency_marked(connection: sqlite3.Connection) -> bool:
        return bool(connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='data_repairs'"
        ).fetchone() and connection.execute(
            "SELECT 1 FROM data_repairs WHERE name='v1-head-recency'"
        ).fetchone())

    @staticmethod
    def _require_recency_repaired(connection: sqlite3.Connection) -> None:
        """A store whose original head-index backfill was never repaired lists newest-first wrongly.

        The repair is a write that only a normal open performs, so a viewer refuses such a store
        instead of showing a misleading order.
        """
        if not SQLiteRepository._recency_marked(connection) and connection.execute("SELECT count(*) FROM head_index WHERE durable_seq=0").fetchone()[0]:
            raise UnsupportedSchema("this store has a pending upgrade; open it once with Nexus before viewing it")

    def _connect_read_only(self) -> sqlite3.Connection:
        uri = "file:" + quote(os.path.abspath(self.path), safe="/") + "?mode=ro"
        connection = None
        try:
            connection = sqlite3.connect(uri, uri=True, timeout=5, isolation_level=None)
            connection.execute("PRAGMA query_only = ON")
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("PRAGMA foreign_keys = ON")
            # A retired store keeps its inode and carries only a marker, so the version is
            # checked on every connection rather than trusted from the last one.
            if connection.execute("PRAGMA user_version").fetchone()[0] != self.SCHEMA_VERSION:
                raise UnsupportedSchema("database schema is not supported for read-only access")
            return connection
        except sqlite3.Error as error:
            if connection is not None:
                connection.close()
            raise StorageIntegrityError("storage unavailable") from error
        except BaseException:
            if connection is not None:
                connection.close()
            raise

    _pinned: "_SnapshotConnection | None" = None

    @contextmanager
    def read_snapshot(self) -> Iterator["SQLiteRepository"]:
        """Run several reads against one consistent view of a read-only store.

        A forget that commits while the block runs is invisible to every read inside it,
        so a response assembled from several calls is either all before or all after it.
        """
        if not self._read_only:
            raise UnsupportedRuntime("snapshots are only available on a read-only repository")
        if self._pinned is not None:
            yield self
            return
        connection = self._connect_read_only()
        try:
            connection.execute("BEGIN")
            connection.execute("SELECT generation FROM index_state WHERE id=1").fetchone()  # fixes the snapshot
            self._pinned = _SnapshotConnection(connection)
            yield self
        except sqlite3.Error as error:
            raise StorageIntegrityError("storage operation failed") from error
        finally:
            self._pinned = None
            try:
                connection.rollback()
            finally:
                connection.close()

    def _connect(self) -> sqlite3.Connection:
        if self._pinned is not None:
            return self._pinned
        if self._read_only:
            return self._connect_read_only()
        connection = None
        try:
            connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
            connection.execute("PRAGMA busy_timeout = 5000")
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA synchronous = FULL")
            return connection
        except BaseException:
            if connection is not None:
                connection.close()
            raise

    @staticmethod
    def _script(name: str) -> str:
        return files("nexus_memory.storage.migrations").joinpath(name).read_text()

    def _probe_fts5(self) -> None:
        """Establish FTS5 by executing it. Compile options are diagnostic, not capability."""
        probe = None
        try:
            probe = sqlite3.connect(":memory:")
            probe.execute("CREATE VIRTUAL TABLE probe USING fts5(body)")
            probe.execute("INSERT INTO probe(body) VALUES('nexus capability probe')")
            matched = probe.execute("SELECT count(*) FROM probe WHERE probe MATCH 'capability'").fetchone()[0]
            if matched != 1:
                raise UnsupportedRuntime("SQLite FTS5 support is required")
        except sqlite3.Error as error:
            raise UnsupportedRuntime("SQLite FTS5 support is required") from error
        finally:
            if probe is not None:
                probe.close()

    def _apply_migration_002(self, connection: sqlite3.Connection) -> None:
        for statement in self._script("002_search.sql").split(";"):
            if statement.strip():
                connection.execute(statement)
        self._backfill_index(connection)

    def _backfill_index(self, connection: sqlite3.Connection) -> None:
        rows = connection.execute(
            "SELECT m.namespace,m.actor,m.memory_id,r.revision_id,r.blob_id,r.kind,r.tags_json,"
            "r.created_at,r.parent_revision_id,CAST(b.body AS TEXT)"
            " FROM memories m"
            " JOIN revisions r ON r.namespace=m.namespace AND r.actor=m.actor"
            "   AND r.memory_id=m.memory_id AND r.revision_id=m.current_revision_id"
            " JOIN blobs b ON b.id=r.blob_id"
            " WHERE m.tombstoned=0"
        ).fetchall()
        for row in rows:
            namespace, actor, memory_id, revision_id, blob_id, kind, tags_json, created_at, parent, body = row
            seq = connection.execute(
                "INSERT INTO head_index(namespace,actor,memory_id,revision_id,blob_id,kind,tags_json,"
                "created_at,durable_seq,has_parent) VALUES(?,?,?,?,?,?,?,?,0,?)",
                (namespace, actor, memory_id, revision_id, blob_id, kind, tags_json, created_at, 1 if parent else 0),
            ).lastrowid
            self._index_tags(connection, seq, tuple(json.loads(tags_json)))
            connection.execute("INSERT INTO head_fts(rowid,body) VALUES(?,?)", (seq, body))

    _STEM_TOKENIZER = "porter unicode61"

    def _stored_profile(self, connection: sqlite3.Connection) -> str:
        return connection.execute("SELECT profile FROM search_profile WHERE id=1").fetchone()[0]

    def _apply_profile(self, connection: sqlite3.Connection) -> None:
        """Bring the auxiliary search structures into line with the requested profile.

        Rebuilding is unconditional when the profile changes, because an FTS5 table's
        tokenizer is fixed at creation: a profile switch is a drop and a rebuild, not an
        ALTER. Doing it here keeps the profile a property of the database, so a caller
        cannot half-open one database under two tokenisers.
        """
        stored = self._stored_profile(connection)
        if stored == self.index_profile:
            return
        connection.execute("DROP TABLE IF EXISTS head_fts_stem")
        connection.execute("DROP TABLE IF EXISTS head_fts_prose")
        if stored == "stem" or self.index_profile == "stem":
            connection.execute("DROP TABLE IF EXISTS head_fts")
            tokenizer = f",tokenize='{self._STEM_TOKENIZER}'" if self.index_profile == "stem" else ""
            connection.execute(
                "CREATE VIRTUAL TABLE head_fts USING fts5(body,content='head_body',content_rowid='rowid'" + tokenizer + ")"
            )
            connection.execute("INSERT INTO head_fts(head_fts) VALUES('rebuild')")
        if self.index_profile == "dual":
            connection.execute(
                "CREATE VIRTUAL TABLE head_fts_stem USING fts5(body,content='head_body',content_rowid='rowid'"
                f",tokenize='{self._STEM_TOKENIZER}')"
            )
            connection.execute("INSERT INTO head_fts_stem(head_fts_stem) VALUES('rebuild')")
        if self.index_profile == "split":
            # Not external content: the prose index holds a filtered copy of the body, so the
            # stemmer never sees an identifier. That copy is a real storage cost, and it is
            # meant to be visible to the storage gate rather than hidden behind a view.
            connection.execute(
                f"CREATE VIRTUAL TABLE head_fts_prose USING fts5(body,tokenize='{self._STEM_TOKENIZER}')"
            )
            for seq, body in connection.execute("SELECT rowid,body FROM head_body").fetchall():
                connection.execute(
                    "INSERT INTO head_fts_prose(rowid,body) VALUES(?,?)", (seq, _prose_text(body))
                )
        connection.execute("UPDATE search_profile SET profile=? WHERE id=1", (self.index_profile,))

    def _history_tokenizer(self) -> str:
        """The historical index is tokenised as the head index for the profile in force.

        Matching the head tokenizer is the point: a query that reaches a current head
        through the porter stemmer must reach a superseded body the same way, or the two
        channels would disagree about what a term is and the comparison between them
        would be a comparison of tokenisers.
        """
        return "" if self.index_profile == "exact" else f",tokenize='{self._STEM_TOKENIZER}'"

    def _stored_history_profile(self, connection: sqlite3.Connection) -> str:
        """The history profile this database was last opened under.

        The table is created only when a history profile is actually asked for. A
        database that never leaves the shipped default carries no trace of this feature —
        not the index, not the state row, not the page that would hold it.
        """
        exists = connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE name='history_profile'"
        ).fetchone()[0]
        if not exists:
            return "none"
        return connection.execute("SELECT profile FROM history_profile WHERE id=1").fetchone()[0]

    def _apply_history_profile(self, connection: sqlite3.Connection) -> None:
        """Bring the historical index into line with the requested profile.

        Unconditional drop and rebuild on any change, for the same reason the search
        profile rebuilds: an FTS5 tokenizer is fixed at creation, and a window profile
        holds a different row set than a full one. A database opened under ``none``
        carries no historical structure at all, so the shipped default pays nothing.
        """
        stored = self._stored_history_profile(connection)
        if stored == self.history_profile and stored == "none":
            return
        if stored == self.history_profile and self._history_tokenizer_matches(connection):
            return
        connection.execute("DROP TABLE IF EXISTS revision_fts")
        connection.execute("DROP VIEW IF EXISTS revision_body")
        connection.execute("DROP TABLE IF EXISTS revision_index")
        if self.history_profile != "none":
            connection.execute(
                "CREATE TABLE revision_index ("
                "seq INTEGER PRIMARY KEY, namespace TEXT NOT NULL, actor TEXT NOT NULL,"
                "memory_id TEXT NOT NULL, revision_id TEXT NOT NULL,"
                "blob_id INTEGER NOT NULL REFERENCES blobs(id), kind TEXT NOT NULL,"
                "tags_json TEXT NOT NULL, created_at TEXT NOT NULL,"
                "UNIQUE(namespace, actor, memory_id, revision_id))"
            )
            connection.execute(
                "CREATE INDEX revision_index_memory ON revision_index(namespace, actor, memory_id, seq)"
            )
            connection.execute(
                "CREATE VIEW revision_body AS SELECT x.seq AS rowid, CAST(b.body AS TEXT) AS body"
                " FROM revision_index x JOIN blobs b ON b.id = x.blob_id"
            )
            connection.execute(
                "CREATE VIRTUAL TABLE revision_fts USING fts5(body,content='revision_body',"
                "content_rowid='rowid'" + self._history_tokenizer() + ")"
            )
            self._backfill_history(connection)
        connection.execute(
            "CREATE TABLE IF NOT EXISTS history_profile("
            "id INTEGER PRIMARY KEY CHECK(id = 1), profile TEXT NOT NULL)"
        )
        connection.execute("INSERT OR REPLACE INTO history_profile(id,profile) VALUES(1,?)", (self.history_profile,))

    def _history_tokenizer_matches(self, connection: sqlite3.Connection) -> bool:
        """Whether the existing historical index was built under the current tokenizer.

        The search profile can change under a database whose history profile did not, and
        that changes what the historical index should hold. Rebuilding on that is not
        optional: an index built with one tokenizer answers a different question.
        """
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE name='revision_fts'"
        ).fetchone()
        if row is None:
            return self.history_profile == "none"
        wanted = self._history_tokenizer().replace(",tokenize=", "").strip("'")
        return (wanted in row[0]) if wanted else ("tokenize" not in row[0])

    def _backfill_history(self, connection: sqlite3.Connection) -> None:
        rows = connection.execute(
            "SELECT r.namespace,r.actor,r.memory_id,r.revision_id,r.blob_id,r.kind,r.tags_json,"
            "r.created_at,CAST(b.body AS TEXT)"
            " FROM revisions r"
            " JOIN memories m ON m.namespace=r.namespace AND m.actor=r.actor AND m.memory_id=r.memory_id"
            " JOIN blobs b ON b.id=r.blob_id"
            " WHERE m.tombstoned=0 AND m.current_revision_id<>r.revision_id"
            " ORDER BY r.rowid"
        ).fetchall()
        for row in rows:
            self._history_insert(connection, *row)
        if self.history_profile == "window3":
            for (namespace, actor, memory_id) in connection.execute(
                "SELECT DISTINCT namespace,actor,memory_id FROM revision_index"
            ).fetchall():
                self._history_prune(connection, namespace, actor, memory_id)

    def _history_insert(self, db: sqlite3.Connection, namespace: str, actor: str, memory_id: str,
                        revision_id: str, blob_id: int, kind: str, tags_json: str,
                        created_at: str, body: str) -> None:
        cursor = db.execute(
            "INSERT OR IGNORE INTO revision_index(namespace,actor,memory_id,revision_id,blob_id,"
            "kind,tags_json,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (namespace, actor, memory_id, revision_id, blob_id, kind, tags_json, created_at),
        )
        if cursor.rowcount:  # an ignored duplicate must not write a second FTS row
            db.execute("INSERT INTO revision_fts(rowid,body) VALUES(?,?)", (cursor.lastrowid, body))

    def _history_prune(self, db: sqlite3.Connection, namespace: str, actor: str, memory_id: str) -> None:
        """Keep only the most recent window of superseded revisions for one memory.

        Insertion order is chronological, so ``seq`` orders history without consulting a
        timestamp that a caller could have supplied.
        """
        stale = db.execute(
            "SELECT x.seq,CAST(b.body AS TEXT) FROM revision_index x JOIN blobs b ON b.id=x.blob_id"
            " WHERE x.namespace=? AND x.actor=? AND x.memory_id=? AND x.seq NOT IN ("
            "SELECT seq FROM revision_index WHERE namespace=? AND actor=? AND memory_id=?"
            " ORDER BY seq DESC LIMIT ?)",
            (namespace, actor, memory_id, namespace, actor, memory_id, self.HISTORY_WINDOW),
        ).fetchall()
        for seq, body in stale:
            db.execute("INSERT INTO revision_fts(revision_fts,rowid,body) VALUES('delete',?,?)", (seq, body))
            db.execute("DELETE FROM revision_index WHERE seq=?", (seq,))

    def _history_add(self, db: sqlite3.Connection, scope: Scope, memory_id: str, revision_id: str) -> None:
        """Record the revision that has just stopped being the head."""
        if self.history_profile == "none":
            return
        row = db.execute(
            "SELECT r.blob_id,r.kind,r.tags_json,r.created_at,CAST(b.body AS TEXT) FROM revisions r"
            " JOIN blobs b ON b.id=r.blob_id"
            " WHERE r.namespace=? AND r.actor=? AND r.memory_id=? AND r.revision_id=?",
            (scope.namespace, scope.actor, memory_id, revision_id),
        ).fetchone()
        if row is None:
            return
        self._history_insert(db, scope.namespace, scope.actor, memory_id, revision_id, *row)
        if self.history_profile == "window3":
            self._history_prune(db, scope.namespace, scope.actor, memory_id)

    def _history_remove_memory(self, db: sqlite3.Connection, scope: Scope, memory_id: str) -> None:
        """A forgotten memory leaves no historical rows behind.

        The eligibility join in ``search_history`` would filter them anyway. Deleting
        them as well is the same belt-and-braces the head index already uses: two
        independent reasons why forgotten content cannot surface, not one.
        """
        if self.history_profile == "none":
            return
        rows = db.execute(
            "SELECT x.seq,CAST(b.body AS TEXT) FROM revision_index x JOIN blobs b ON b.id=x.blob_id"
            " WHERE x.namespace=? AND x.actor=? AND x.memory_id=?",
            (scope.namespace, scope.actor, memory_id),
        ).fetchall()
        for seq, body in rows:
            db.execute("INSERT INTO revision_fts(revision_fts,rowid,body) VALUES('delete',?,?)", (seq, body))
            db.execute("DELETE FROM revision_index WHERE seq=?", (seq,))

    # The journal-mode switch is the one statement in initialization that a busy handler
    # does not protect, so its budget is spelled out here rather than left to ``timeout``.
    WAL_SWITCH_BUDGET_SECONDS = 5.0
    WAL_SWITCH_RETRY_SECONDS = 0.05

    @classmethod
    def _establish_wal(cls, connection: sqlite3.Connection) -> None:
        """Put the database in WAL, tolerating a concurrent opener doing the same.

        Eight processes opening one fresh store at once raced: seven switched the journal
        and the eighth got ``SQLITE_BUSY``, about one run in fifteen. (Observed in
        ``artifacts/diagnostics/initialization-20260912T104251Z-3648-c88c59d0.json``.)

        The busy handler is not the blanket protection it looks like here. Measured against
        a rollback-mode database, a rival holding EXCLUSIVE or SHARED *is* waited out --
        ``PRAGMA busy_timeout`` covers those, and the switch only fails if the rival
        outlasts the whole budget. A rival holding RESERVED is different: SQLite returns
        ``SQLITE_BUSY`` immediately, without consulting the busy handler at all, because
        waiting for a write transaction to finish while it may be waiting on us is the
        deadlock it refuses to enter. That is the case that fired -- the first opener takes
        RESERVED for its own migrations the moment it finishes converting, and an opener
        that read the old journal mode just before then walks straight into it.

        So the budget here is ours, not SQLite's: retry the switch, re-reading the mode
        each time, until either it takes or the budget runs out. Reading first is also what
        makes the common case free -- a store that is already WAL is left alone. (That read
        is an optimisation only; setting WAL on a WAL database is already a no-op that
        takes no lock.)
        """
        deadline = time.monotonic() + cls.WAL_SWITCH_BUDGET_SECONDS
        while True:
            if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                return
            try:
                journal_mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            except sqlite3.OperationalError:
                # Someone else holds the database. Fall through to the budget check: either
                # they finish the switch and the next read sees WAL, or we run out of time
                # and the caller reports a failed initialization as before.
                journal_mode = ""
            if journal_mode.lower() == "wal":
                return
            if time.monotonic() >= deadline:
                raise StorageIntegrityError("storage initialization failed")
            time.sleep(cls.WAL_SWITCH_RETRY_SECONDS)

    def _repair_legacy_recency(self, db: sqlite3.Connection) -> None:
        """Restore sequence numbers lost by the original v1 head-index backfill.

        The index shape is unchanged. A transactional marker keeps existing schema-4
        executables compatible and makes subsequent opens skip the historical scan.
        """
        db.execute("CREATE TABLE IF NOT EXISTS data_repairs (name TEXT PRIMARY KEY) WITHOUT ROWID")
        marker = db.execute("INSERT OR IGNORE INTO data_repairs VALUES ('v1-head-recency')")
        if not marker.rowcount:
            return
        legacy_heads = db.execute("SELECT count(*) FROM head_index WHERE durable_seq=0").fetchone()[0]
        if not legacy_heads:
            return
        updated = db.execute(
            "UPDATE head_index AS h SET durable_seq=r.durable_seq FROM receipts AS r"
            " WHERE h.durable_seq=0 AND r.namespace=h.namespace AND r.actor=h.actor"
            " AND r.memory_id=h.memory_id AND r.revision_id=h.revision_id"
            " AND r.operation IN ('record','revise')"
        )
        if updated.rowcount != legacy_heads:
            raise StorageIntegrityError("a migrated head has no matching write receipt")
        self._bump_generation(db)

    def _allocate_store_id(self) -> str:
        return str(uuid.uuid4())

    def _apply_migration_005(self, connection: sqlite3.Connection) -> None:
        # The dispatcher owns the entire transaction, including user_version. Never
        # use executescript here: it can commit ahead of the first DDL statement.
        for statement in self._script("005_space_identity.sql").split(";"):
            if statement.strip():
                connection.execute(statement)
        store_id = self._allocate_store_id()
        connection.execute("INSERT INTO store_identity(id,store_id) VALUES(1,?)", (store_id,))
        for scope in inventory_partitions(connection, self._configured_scope):
            connection.execute("INSERT INTO space_partitions(store_id,namespace,actor,space_id) VALUES(?,?,?,?)",
                               (store_id, scope.namespace, scope.actor, str(uuid.uuid4())))
        connection.execute("INSERT INTO revision_provenance(namespace,actor,memory_id,revision_id) "
                           "SELECT namespace,actor,memory_id,revision_id FROM revisions")
        connection.execute("INSERT INTO operation_provenance(namespace,actor,receipt_key) "
                           "SELECT namespace,actor,idempotency_key FROM receipts")

    def _supported_version(self, connection: sqlite3.Connection) -> int:
        version = connection.execute("PRAGMA user_version").fetchone()[0]
        if version > self._target_schema_version:
            raise UnsupportedSchema("database schema is newer than this application")
        return version

    def _open_is_current(self, db: sqlite3.Connection) -> bool:
        """Inspect one read snapshot without creating even the optional profile table."""
        return (db.execute("PRAGMA user_version").fetchone()[0] == self._target_schema_version
                and self._recency_marked(db)
                and self._stored_profile(db) == self.index_profile
                and self._stored_history_profile(db) == self.history_profile
                and (self.history_profile == "none" or self._history_tokenizer_matches(db)))

    def _migrate(self) -> None:
        connection = None
        try:
            self._probe_fts5()
            connection = self._connect()
            self._supported_version(connection)  # Refuse before changing journal mode.
            self._establish_wal(connection)
            connection.execute("BEGIN")
            current = self._open_is_current(connection)
            connection.commit()
            if current:
                return
            # Never upgrade a stale WAL snapshot. Read the version and all maintenance
            # state afresh under the writer lock in case another opener got here first.
            connection.execute("BEGIN IMMEDIATE")
            version = self._supported_version(connection)  # Recheck under the write lock.
            if version == 0:
                for statement in self._script("001_initial.sql").split(";"):
                    if statement.strip():
                        connection.execute(statement)
                version = 1
            if version == 1:
                self._apply_migration_002(connection)
                version = 2
            if version == 2:
                for statement in self._script("003_search_profile.sql").split(";"):
                    if statement.strip():
                        connection.execute(statement)
                version = 3
            if version == 3:
                # Additive: three tables, no backfill, no row rewritten. A failure rolls the
                # database back to version 3 with the transaction.
                for statement in self._script("004_repositories.sql").split(";"):
                    if statement.strip():
                        connection.execute(statement)
                version = 4
            if version == 4 and self._target_schema_version >= self.OWNER_SCHEMA_VERSION:
                self._apply_migration_005(connection)
                version = 5
            if version == 5 and self._target_schema_version == 6:
                for statement in self._script("006_graph.sql").split(";"):
                    if statement.strip():
                        connection.execute(statement)
                version = 6
            connection.execute(f"PRAGMA user_version = {version}")
            self._repair_legacy_recency(connection)
            self._apply_profile(connection)
            self._apply_history_profile(connection)
            connection.commit()
        except NexusError:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise
        except sqlite3.Error as error:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise StorageIntegrityError("storage initialization failed") from error
        finally:
            if connection is not None:
                connection.close()

    def _before_commit(self) -> None:
        pass

    def _after_commit(self) -> None:
        pass

    @contextmanager
    def _transaction(self, *, secure_delete: bool = False) -> Iterator[sqlite3.Connection]:
        connection = None
        try:
            connection = self._connect()
            if secure_delete:
                connection.execute("PRAGMA secure_delete = ON")
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            self._before_commit()
            connection.commit()
            self._after_commit()
        except NexusError:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise
        except sqlite3.Error as error:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise StorageIntegrityError("storage operation failed") from error
        except BaseException:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _receipt(row: tuple) -> WriteReceipt:
        return WriteReceipt(row[0], row[1], row[2], row[3], row[4])

    def _retry(self, db: sqlite3.Connection, scope: Scope, key: str, digest: str) -> WriteReceipt | None:
        row = db.execute(
            "SELECT memory_id,revision_id,operation_id,durable_seq,operation,request_digest FROM receipts WHERE namespace=? AND actor=? AND idempotency_key=?",
            (scope.namespace, scope.actor, key),
        ).fetchone()
        # Includes reference retries satisfied by the read-only receipt lookup. If the
        # precheck misses, the subsequent lookup under BEGIN IMMEDIATE decides the race.
        if observation := write_observation.get():
            observation.replayed = row is not None
        if row is None:
            return None
        if row[5] != digest:
            raise IdempotencyConflict("idempotency key was used for a different request")
        return self._receipt(row[:5])

    @staticmethod
    def _ids() -> tuple[str, str]:
        return str(uuid.uuid4()), str(uuid.uuid4())

    def _blob(self, db: sqlite3.Connection, scope: Scope, body: bytes, digest: bytes) -> int:
        row = db.execute("SELECT id,body FROM blobs WHERE namespace=? AND actor=? AND digest=?", (scope.namespace, scope.actor, digest)).fetchone()
        if row is not None:
            if bytes(row[1]) != body:
                raise StorageIntegrityError("storage integrity check failed")
            return row[0]
        cursor = db.execute("INSERT INTO blobs(namespace,actor,digest,body) VALUES(?,?,?,?)", (scope.namespace, scope.actor, digest, body))
        return cursor.lastrowid

    def _index_tags(self, db: sqlite3.Connection, seq: int, tags: tuple[str, ...]) -> None:
        for tag in tags:
            db.execute("INSERT OR IGNORE INTO tags(tag) VALUES(?)", (tag,))
            tag_id = db.execute("SELECT id FROM tags WHERE tag=?", (tag,)).fetchone()[0]
            db.execute("INSERT OR IGNORE INTO head_tags(seq,tag_id) VALUES(?,?)", (seq, tag_id))

    def _index_add(self, db: sqlite3.Connection, scope: Scope, memory_id: str, revision_id: str, blob_id: int,
                   item: MemoryInput, created_at: str, durable_seq: int, has_parent: bool) -> None:
        seq = db.execute(
            "INSERT INTO head_index(namespace,actor,memory_id,revision_id,blob_id,kind,tags_json,"
            "created_at,durable_seq,has_parent) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (scope.namespace, scope.actor, memory_id, revision_id, blob_id, item.kind,
             json.dumps(item.tags), created_at, durable_seq, 1 if has_parent else 0),
        ).lastrowid
        self._index_tags(db, seq, item.tags)
        db.execute("INSERT INTO head_fts(rowid,body) VALUES(?,?)", (seq, item.content))
        if self.index_profile == "dual":
            db.execute("INSERT INTO head_fts_stem(rowid,body) VALUES(?,?)", (seq, item.content))
        elif self.index_profile == "split":
            db.execute("INSERT INTO head_fts_prose(rowid,body) VALUES(?,?)", (seq, _prose_text(item.content)))

    def _index_remove(self, db: sqlite3.Connection, scope: Scope, memory_id: str) -> None:
        """External content does not self-synchronise: the prior body must be supplied to delete."""
        row = db.execute(
            "SELECT h.seq,CAST(b.body AS TEXT) FROM head_index h JOIN blobs b ON b.id=h.blob_id"
            " WHERE h.namespace=? AND h.actor=? AND h.memory_id=?",
            (scope.namespace, scope.actor, memory_id),
        ).fetchone()
        if row is None:
            return
        seq, body = row
        db.execute("INSERT INTO head_fts(head_fts,rowid,body) VALUES('delete',?,?)", (seq, body))
        if self.index_profile == "dual":
            db.execute("INSERT INTO head_fts_stem(head_fts_stem,rowid,body) VALUES('delete',?,?)", (seq, body))
        elif self.index_profile == "split":
            db.execute("DELETE FROM head_fts_prose WHERE rowid=?", (seq,))
        db.execute("DELETE FROM head_tags WHERE seq=?", (seq,))
        db.execute("DELETE FROM head_index WHERE seq=?", (seq,))

    def _bump_generation(self, db: sqlite3.Connection) -> None:
        db.execute("UPDATE index_state SET generation = generation + 1 WHERE id = 1")

    @staticmethod
    def _generation(db: sqlite3.Connection) -> int:
        return db.execute("SELECT generation FROM index_state WHERE id = 1").fetchone()[0]

    def receipt(self, scope: Scope, key: str, digest: str) -> WriteReceipt | None:
        """The pre-check a reference-carrying write runs before verification.

        It decides nothing: it can only short-circuit to a receipt that is already
        committed, and the authoritative check inside the write transaction is unchanged.
        A key reused for a different payload conflicts here exactly as it would inside
        the transaction, so a retry that would have conflicted also never invokes git.
        """
        db = None
        try:
            db = self._connect()
            with closing(db):
                db.execute("BEGIN")
                found = self._retry(db, scope, key, digest)
                db.commit()
                return found
        except NexusError:
            raise
        except sqlite3.Error as error:
            raise StorageIntegrityError("storage operation failed") from error

    def _operation_retry(self, db: sqlite3.Connection, scope: Scope, operation: OperationRef,
                         command_digest: str) -> WriteReceipt | None:
        row = db.execute(
            "SELECT r.memory_id,r.revision_id,r.operation_id,r.durable_seq,r.operation,k.command_digest "
            "FROM operation_keys k JOIN receipts r ON (r.namespace,r.actor,r.idempotency_key) = "
            "(k.namespace,k.actor,k.receipt_key) WHERE k.namespace=? AND k.actor=? AND k.family='exact' "
            "AND k.writer_stream_id=? AND k.operation_key=?",
            (scope.namespace, scope.actor, operation.writer_stream_id, operation.operation_key),
        ).fetchone()
        if observation := write_observation.get():
            observation.replayed = row is not None
        if row is None:
            return None
        if row[5] != command_digest:
            raise IdempotencyConflict("operation was used for a different command")
        return self._receipt(row[:5])

    def receipt_for_operation(self, scope: Scope, operation: OperationRef, command_digest: str) -> WriteReceipt | None:
        try:
            with closing(self._connect()) as db:
                return self._operation_retry(db, scope, operation, command_digest)
        except sqlite3.Error as error:
            raise StorageIntegrityError("operation receipt lookup failed") from error

    @staticmethod
    def _unused_receipt_key(db: sqlite3.Connection, scope: Scope) -> str:
        while True:
            key = str(uuid.uuid4())
            if not db.execute("SELECT 1 FROM receipts WHERE namespace=? AND actor=? AND idempotency_key=?",
                              (scope.namespace, scope.actor, key)).fetchone():
                return key

    def commit_prepared(self, command: PreparedMutation) -> WriteReceipt:
        return self._apply_prepared(command, self._transaction())

    def _apply_prepared(self, command, transaction) -> WriteReceipt:
        """Share receipt/CAS/provenance logic with the broker-owned transaction."""
        scope, ctx = command.scope, command.context
        partition = (scope.namespace, scope.actor)
        with transaction as db:
            key, digest = command.key, command.digest
            if ctx is None:
                retry = self._retry(db, scope, key, digest)
            else:
                if ctx.operation.operation_key != key or not db.execute(
                    "SELECT 1 FROM space_partitions WHERE namespace=? AND actor=? AND space_id=?",
                    (*partition, ctx.space_id),
                ).fetchone():
                    raise InvalidInput("operation context differs from destination or key")
                retry = self._operation_retry(db, scope, ctx.operation, command.command_digest)
            if retry is not None:
                return retry
            if command.replay is not None:
                raise StorageIntegrityError("prepared receipt is absent at destination")
            if ctx is not None:
                key = self._unused_receipt_key(db, scope)
                sources = ctx.publication_sources or ()
                # No trusted cross-space resolver/fence exists at this layer.
                if any(ref.space_id != ctx.space_id for ref in sources):
                    raise InvalidInput("publication source outside destination")
                for ref in sources:
                    if self._head(db, scope, ref.memory_id)[0] != ref.revision_id:
                        raise RevisionConflict("publication source changed")
            if command.operation == "record":
                receipt = self._record(db, scope, command.item, key, digest, command.references, command.digest_version)
            elif command.operation == "revise":
                receipt = self._revise(db, scope, command.target, command.expected, command.item, key, digest,
                                       command.references, command.digest_version)
            elif command.operation == "forget":
                receipt = self._forget(db, scope, command.target, command.expected, key, digest)
            else:
                raise InvalidInput("unknown mutation")
            if ctx is not None:
                attribution = (ctx.principal_id, ctx.agent_id, ctx.session_id, ctx.run_id, ctx.source_event_id)
                if command.operation != "forget":
                    db.execute("INSERT INTO revision_provenance VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                               (*partition, receipt.memory_id, receipt.revision_id, *attribution,
                                command.compat_json, command.sources_json, ctx.visibility_role))
                db.execute("INSERT INTO operation_provenance VALUES(?,?,?,?,?,?,?,?)", (*partition, key, *attribution))
                db.execute("INSERT INTO operation_keys VALUES(?,?,'exact',?,?,?,?,?)",
                           (*partition, ctx.operation.writer_stream_id, ctx.operation.operation_key,
                            EXACT_COMMAND_VERSION, command.command_digest, key))
            return receipt

    def _store_references(self, db: sqlite3.Connection, scope: Scope, memory_id: str, revision_id: str,
                          references: tuple[VerifiedReference, ...]) -> None:
        for reference in references:
            db.execute(
                "INSERT INTO revision_references(namespace,actor,memory_id,revision_id,repository_id,"
                "commit_oid,path,object_oid,entry_type,mode,checked_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (scope.namespace, scope.actor, memory_id, revision_id, reference.repository_id,
                 reference.commit_oid, reference.path, reference.object_oid, reference.entry_type,
                 reference.mode, reference.checked_at),
            )

    def _references(self, db: sqlite3.Connection, scope: Scope, memory_id: str,
                    revision_ids: tuple[str, ...]) -> dict[str, tuple[VerifiedReference, ...]]:
        if not revision_ids:
            return {}
        placeholders = ",".join("?" * len(revision_ids))
        rows = db.execute(
            "SELECT revision_id,repository_id,commit_oid,path,object_oid,entry_type,mode,checked_at"
            " FROM revision_references WHERE namespace=? AND actor=? AND memory_id=?"
            f" AND revision_id IN ({placeholders}) ORDER BY revision_id,commit_oid,path",
            (scope.namespace, scope.actor, memory_id, *revision_ids),
        ).fetchall()
        grouped: dict[str, list[VerifiedReference]] = {}
        for row in rows:
            grouped.setdefault(row[0], []).append(VerifiedReference(*row[1:]))
        return {revision_id: tuple(items) for revision_id, items in grouped.items()}

    def _hit_references(self, db: sqlite3.Connection, scope: Scope,
                        pairs: list[tuple[str, str]]) -> dict[tuple[str, str], tuple[VerifiedReference, ...]]:
        """Load the reference evidence for one page of hits.

        The work this does is bounded by the page, not by the scope. The form shipped
        through ``cdf51e7`` was not: it is retained outside production as
        ``tests/core/evidence_control.py``, which substitutes itself for
        ``_evidence_sql`` to serve as the control arm of the evidence-loading
        experiment and as a differential-testing oracle. There is one production form.
        """
        if not pairs:
            return {}
        # Distinct pairs only. A page carries one row per memory so this changes nothing
        # today, but the shipped form joins against these rows and would multiply a
        # duplicate where the retained control's OR-list would absorb it. The two must not
        # be able to disagree for a reason as incidental as that.
        unique = list(dict.fromkeys(pairs))
        statement, parameters = self._evidence_sql(scope, unique)
        rows = db.execute(statement, parameters).fetchall()
        grouped: dict[tuple[str, str], list[VerifiedReference]] = {}
        for row in rows:
            grouped.setdefault((row[0], row[1]), []).append(VerifiedReference(*row[2:]))
        return {pair: tuple(items) for pair, items in grouped.items()}

    def _evidence_sql(self, scope: Scope,
                      pairs: list[tuple[str, str]]) -> tuple[str, list]:
        """The page's pairs drive the lookup, one seek each on the primary key's autoindex.

        ``CROSS JOIN`` is a plan constraint, not a semantic one: in SQLite it is an inner
        join that the planner may not reorder. It is what makes the cost bounded. Written
        as a plain join, the planner is free to lead with ``revision_references`` and scan
        the whole ``(namespace, actor)`` partition instead -- which is what it does, and it
        was measured at roughly 4,800x the work of this form on a 20,000-memory scope.

        This is the seam the retained control substitutes itself at. It is a method for
        that reason and for no other; production selects nothing here.
        """
        values = ",".join("(?,?)" for _ in pairs)
        parameters: list = []
        for memory_id, revision_id in pairs:
            parameters.extend([memory_id, revision_id])
        parameters.extend([scope.namespace, scope.actor])
        columns = ",".join("r." + column for column in
                           ("memory_id,revision_id," + self.REFERENCE_COLUMNS).split(","))
        return (
            f"WITH pairs(memory_id,revision_id) AS (VALUES {values})"
            f" SELECT {columns} FROM pairs p CROSS JOIN revision_references r"
            " ON r.namespace=? AND r.actor=? AND r.memory_id=p.memory_id"
            " AND r.revision_id=p.revision_id"
            " ORDER BY r.memory_id,r.revision_id,r.commit_oid,r.path",
            parameters,
        )

    def bind_checkout(self, scope: Scope, token: str, locator: str | None, object_format: str,
                      repository_id: str | None = None) -> RepositoryBinding:
        """Bind a published checkout token to a repository identity, in one immediate transaction.

        ``BEGIN IMMEDIATE`` serialises registrations, so of two processes that published
        the same token the second one reads the row the first one wrote and returns the
        same mapping rather than minting a second identity. A token with no row is adopted
        under a new identity here, or under ``repository_id`` when the operator asks for a
        deliberate association; a token that already maps to a different identity than the
        one asked for is a mismatch.
        """
        if object_format not in ("sha1", "sha256"):
            raise RepositoryMismatch("unsupported repository object format")
        with self._transaction() as db:
            now = datetime.now(UTC).isoformat()
            row = db.execute(
                "SELECT c.repository_id,r.object_format,r.locator FROM repository_checkouts c"
                " JOIN repositories r ON r.namespace=c.namespace AND r.actor=c.actor AND r.repository_id=c.repository_id"
                " WHERE c.namespace=? AND c.actor=? AND c.token=?",
                (scope.namespace, scope.actor, token),
            ).fetchone()
            if row is not None:
                bound_id, stored_format, stored_locator = row
                if repository_id is not None and repository_id != bound_id:
                    raise RepositoryMismatch("checkout is registered to a different repository")
                if stored_format != object_format:
                    raise RepositoryMismatch("repository object format differs from the registered one")
                if locator is not None and locator != stored_locator:
                    db.execute(
                        "UPDATE repositories SET locator=? WHERE namespace=? AND actor=? AND repository_id=?",
                        (locator, scope.namespace, scope.actor, bound_id),
                    )
                return RepositoryBinding(bound_id, object_format, locator if locator is not None else stored_locator)
            if repository_id is not None:
                existing = db.execute(
                    "SELECT object_format FROM repositories WHERE namespace=? AND actor=? AND repository_id=?",
                    (scope.namespace, scope.actor, repository_id),
                ).fetchone()
                if existing is None:
                    raise RepositoryMismatch("no such repository is registered in this scope")
                if existing[0] != object_format:
                    raise RepositoryMismatch("repository object format differs from the registered one")
                bound_id = repository_id
                if locator is not None:
                    db.execute(
                        "UPDATE repositories SET locator=? WHERE namespace=? AND actor=? AND repository_id=?",
                        (locator, scope.namespace, scope.actor, bound_id),
                    )
            else:
                bound_id = str(uuid.uuid4())
                db.execute(
                    "INSERT INTO repositories(namespace,actor,repository_id,object_format,locator,registered_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (scope.namespace, scope.actor, bound_id, object_format, locator, now),
                )
            db.execute(
                "INSERT INTO repository_checkouts(namespace,actor,token,repository_id,registered_at) VALUES(?,?,?,?,?)",
                (scope.namespace, scope.actor, token, bound_id, now),
            )
            return RepositoryBinding(bound_id, object_format, locator)

    def checkout_binding(self, scope: Scope, token: str) -> RepositoryBinding | None:
        """Read an existing binding without registering anything. Used when git is absent."""
        db = None
        try:
            db = self._connect()
            with closing(db):
                db.execute("BEGIN")
                row = db.execute(
                    "SELECT c.repository_id,r.object_format,r.locator FROM repository_checkouts c"
                    " JOIN repositories r ON r.namespace=c.namespace AND r.actor=c.actor AND r.repository_id=c.repository_id"
                    " WHERE c.namespace=? AND c.actor=? AND c.token=?",
                    (scope.namespace, scope.actor, token),
                ).fetchone()
                db.commit()
                return None if row is None else RepositoryBinding(row[0], row[1], row[2])
        except sqlite3.Error as error:
            raise StorageIntegrityError("storage operation failed") from error

    def _event_and_receipt(self, db: sqlite3.Connection, scope: Scope, key: str, digest: str, memory_id: str, revision_id: str, operation: str, digest_version: int = DIGEST_VERSION) -> WriteReceipt:
        operation_id = str(uuid.uuid4())
        payload = json.dumps({"memory_id": memory_id, "revision_id": revision_id, "operation_id": operation_id, "operation": operation}, separators=(",", ":"))
        cursor = db.execute("INSERT INTO outbox(namespace,actor,operation_id,payload) VALUES(?,?,?,?)", (scope.namespace, scope.actor, operation_id, payload))
        receipt = WriteReceipt(memory_id, revision_id, operation_id, cursor.lastrowid, operation)
        db.execute(
            "INSERT INTO receipts(namespace,actor,idempotency_key,request_digest,memory_id,revision_id,"
            "operation_id,durable_seq,operation,digest_version) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (scope.namespace, scope.actor, key, digest, memory_id, revision_id, operation_id,
             receipt.durable_seq, operation, digest_version),
        )
        return receipt

    def record(self, scope: Scope, item: MemoryInput, key: str, digest: str,
               references: tuple[VerifiedReference, ...] = (), digest_version: int = DIGEST_VERSION) -> WriteReceipt:
        return self.commit_prepared(PreparedMutation(scope, "record", None, None, item, key, digest, digest_version, references))

    def revise(self, scope: Scope, memory_id: str, expected_revision_id: str, item: MemoryInput, key: str, digest: str,
               references: tuple[VerifiedReference, ...] = (), digest_version: int = DIGEST_VERSION) -> WriteReceipt:
        return self.commit_prepared(PreparedMutation(scope, "revise", memory_id, expected_revision_id, item, key, digest, digest_version, references))

    def forget(self, scope: Scope, memory_id: str, expected_revision_id: str, key: str, digest: str) -> WriteReceipt:
        return self.commit_prepared(PreparedMutation(scope, "forget", memory_id, expected_revision_id, None, key, digest, DIGEST_VERSION))

    def _head(self, db: sqlite3.Connection, scope: Scope, memory_id: str) -> tuple[str, int]:
        row = db.execute("SELECT current_revision_id,tombstoned FROM memories WHERE namespace=? AND actor=? AND memory_id=?", (scope.namespace, scope.actor, memory_id)).fetchone()
        if row is None or row[1]:
            raise MemoryNotFound("memory not found")
        return row

    def _record(self, db: sqlite3.Connection, scope: Scope, item: MemoryInput, key: str, digest: str,
               references: tuple[VerifiedReference, ...] = (), digest_version: int = DIGEST_VERSION) -> WriteReceipt:
        body = item.content.encode("utf-8")
        body_digest = hashlib.sha256(body).digest()
        memory_id, revision_id = self._ids()
        blob_id = self._blob(db, scope, body, body_digest)
        created_at = datetime.now(UTC).isoformat()
        db.execute("INSERT INTO memories VALUES(?,?,?,?,0)", (scope.namespace, scope.actor, memory_id, revision_id))
        db.execute("INSERT INTO revisions VALUES(?,?,?,?,?,?,?,?,?,?,?)", (scope.namespace, scope.actor, memory_id, revision_id, None, blob_id, item.kind, json.dumps(item.tags), item.source_uri, item.snapshot, created_at))
        self._store_references(db, scope, memory_id, revision_id, references)
        receipt = self._event_and_receipt(db, scope, key, digest, memory_id, revision_id, "record", digest_version)
        self._index_add(db, scope, memory_id, revision_id, blob_id, item, created_at, receipt.durable_seq, False)
        self._bump_generation(db)
        return receipt

    def _commit_revision(
        self,
        db: sqlite3.Connection,
        scope: Scope,
        memory_id: str,
        head: str,
        item: MemoryInput,
        key: str,
        digest: str,
        references: tuple[VerifiedReference, ...],
        digest_version: int,
    ) -> WriteReceipt:
        body = item.content.encode("utf-8")
        body_digest = hashlib.sha256(body).digest()
        revision_id = str(uuid.uuid4())
        blob_id = self._blob(db, scope, body, body_digest)
        created_at = datetime.now(UTC).isoformat()
        db.execute(
            "INSERT INTO revisions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (scope.namespace, scope.actor, memory_id, revision_id, head, blob_id,
             item.kind, json.dumps(item.tags), item.source_uri, item.snapshot, created_at),
        )
        db.execute(
            "UPDATE memories SET current_revision_id=? WHERE namespace=? AND actor=? AND memory_id=?",
            (revision_id, scope.namespace, scope.actor, memory_id),
        )
        self._store_references(db, scope, memory_id, revision_id, references)
        receipt = self._event_and_receipt(db, scope, key, digest, memory_id, revision_id, "revise", digest_version)
        self._index_remove(db, scope, memory_id)
        self._index_add(db, scope, memory_id, revision_id, blob_id, item, created_at, receipt.durable_seq, True)
        self._history_add(db, scope, memory_id, head)   # the outgoing head
        self._bump_generation(db)
        return receipt

    def revise_patch(
        self,
        scope: Scope,
        memory_id: str,
        expected_revision_id: str,
        patch: MemoryPatch,
        key: str,
        digest: str,
        references: tuple[VerifiedReference, ...] = (),
        digest_version: int = PATCH_DIGEST_VERSION,
    ) -> WriteReceipt:
        with self._transaction() as db:
            if retry := self._retry(db, scope, key, digest):
                return retry
            head, _ = self._head(db, scope, memory_id)
            if head != expected_revision_id:
                raise RevisionConflict("current revision does not match expected revision")
            row = db.execute(
                "SELECT b.body,r.kind,r.tags_json,r.source_uri,r.snapshot"
                " FROM revisions r JOIN blobs b ON b.id=r.blob_id"
                " WHERE r.namespace=? AND r.actor=? AND r.memory_id=? AND r.revision_id=?",
                (scope.namespace, scope.actor, memory_id, head),
            ).fetchone()
            if row is None:
                raise StorageIntegrityError("storage integrity check failed")
            try:
                current_content = bytes(row[0]).decode("utf-8")
                current_kind = row[1]
                current_tags = tuple(json.loads(row[2]))
                current_source_uri = row[3]
                current_snapshot = row[4]
            except (UnicodeError, ValueError) as error:
                raise StorageIntegrityError("storage operation failed") from error

            base_tags = current_tags if patch.tags is UNSET else patch.tags
            if patch.space is UNSET:
                merged_tags = base_tags
            elif patch.space is None:
                merged_tags = without_space(base_tags)
            else:
                merged_tags = with_space(base_tags, patch.space)

            item = MemoryInput(
                content=current_content if patch.content is UNSET else patch.content,  # type: ignore[arg-type]
                kind=current_kind if patch.kind is UNSET else patch.kind,  # type: ignore[arg-type]
                tags=merged_tags,  # type: ignore[arg-type]
                source_uri=current_source_uri if patch.source_uri is UNSET else patch.source_uri,  # type: ignore[arg-type]
                snapshot=current_snapshot if patch.snapshot is UNSET else patch.snapshot,  # type: ignore[arg-type]
            )
            effective_references = (
                self._references(db, scope, memory_id, (head,)).get(head, ())
                if patch.references is UNSET
                else references
            )
            return self._commit_revision(
                db, scope, memory_id, head, item, key, digest, effective_references, digest_version
            )

    def _revise(self, db: sqlite3.Connection, scope: Scope, memory_id: str, expected_revision_id: str, item: MemoryInput, key: str, digest: str,
               references: tuple[VerifiedReference, ...] = (), digest_version: int = DIGEST_VERSION) -> WriteReceipt:
        head, _ = self._head(db, scope, memory_id)
        if head != expected_revision_id:
            raise RevisionConflict("current revision does not match expected revision")
        return self._commit_revision(db, scope, memory_id, head, item, key, digest, references, digest_version)

    def _forget(self, db: sqlite3.Connection, scope: Scope, memory_id: str, expected_revision_id: str, key: str, digest: str) -> WriteReceipt:
        head, _ = self._head(db, scope, memory_id)
        if head != expected_revision_id:
            raise RevisionConflict("current revision does not match expected revision")
        db.execute("UPDATE memories SET tombstoned=1 WHERE namespace=? AND actor=? AND memory_id=?", (scope.namespace, scope.actor, memory_id))
        receipt = self._event_and_receipt(db, scope, key, digest, memory_id, head, "forget")
        self._index_remove(db, scope, memory_id)
        self._history_remove_memory(db, scope, memory_id)
        self._bump_generation(db)
        return receipt

    def purge(
        self,
        scope: Scope,
        *,
        memory_id: str | None = None,
        all_forgotten: bool = False,
        vacuum: bool = True,
    ) -> PurgeReport:
        if (memory_id is not None) == all_forgotten:
            raise InvalidInput("specify either memory_id or all_forgotten=True")

        purged_memories = 0
        purged_revisions = 0
        purged_blobs = 0
        purged_references = 0
        purged_receipts = 0
        purged_outbox = 0

        with self._transaction(secure_delete=True) as db:
            if memory_id is not None:
                row = db.execute(
                    "SELECT memory_id FROM memories WHERE namespace=? AND actor=? AND memory_id=?",
                    (scope.namespace, scope.actor, memory_id),
                ).fetchone()
                if row is None:
                    raise MemoryNotFound("memory not found")
                target_ids = [row[0]]
            else:
                rows = db.execute(
                    "SELECT memory_id FROM memories WHERE namespace=? AND actor=? AND tombstoned=1",
                    (scope.namespace, scope.actor),
                ).fetchall()
                target_ids = [row[0] for row in rows]
                if not target_ids:
                    return PurgeReport(0, 0, 0, 0, 0, 0, vacuumed=False)

            candidate_blob_ids: set[int] = set()
            operation_ids: list[str] = []
            chunk_size = 200
            for start in range(0, len(target_ids), chunk_size):
                chunk = target_ids[start : start + chunk_size]
                placeholders = ",".join("?" * len(chunk))
                blob_rows = db.execute(
                    "SELECT DISTINCT blob_id FROM revisions WHERE namespace=? AND actor=? "
                    f"AND memory_id IN ({placeholders})",
                    (scope.namespace, scope.actor, *chunk),
                ).fetchall()
                candidate_blob_ids.update(int(r[0]) for r in blob_rows)
                op_rows = db.execute(
                    "SELECT operation_id FROM receipts WHERE namespace=? AND actor=? "
                    f"AND memory_id IN ({placeholders})",
                    (scope.namespace, scope.actor, *chunk),
                ).fetchall()
                operation_ids.extend(str(r[0]) for r in op_rows)

            for mid in target_ids:
                self._index_remove(db, scope, mid)
                self._history_remove_memory(db, scope, mid)

            for start in range(0, len(target_ids), chunk_size):
                chunk = target_ids[start : start + chunk_size]
                placeholders = ",".join("?" * len(chunk))
                params = (scope.namespace, scope.actor, *chunk)
                purged_references += db.execute(
                    f"DELETE FROM revision_references WHERE namespace=? AND actor=? AND memory_id IN ({placeholders})",
                    params,
                ).rowcount
                purged_revisions += db.execute(
                    f"DELETE FROM revisions WHERE namespace=? AND actor=? AND memory_id IN ({placeholders})",
                    params,
                ).rowcount
                purged_memories += db.execute(
                    f"DELETE FROM memories WHERE namespace=? AND actor=? AND memory_id IN ({placeholders})",
                    params,
                ).rowcount
                purged_receipts += db.execute(
                    f"DELETE FROM receipts WHERE namespace=? AND actor=? AND memory_id IN ({placeholders})",
                    params,
                ).rowcount
                purged_outbox += db.execute(
                    f"DELETE FROM outbox WHERE namespace=? AND actor=? AND json_extract(payload, '$.memory_id') IN ({placeholders})",
                    params,
                ).rowcount

            for start in range(0, len(operation_ids), chunk_size):
                op_chunk = operation_ids[start : start + chunk_size]
                placeholders = ",".join("?" * len(op_chunk))
                purged_outbox += db.execute(
                    f"DELETE FROM outbox WHERE namespace=? AND actor=? AND operation_id IN ({placeholders})",
                    (scope.namespace, scope.actor, *op_chunk),
                ).rowcount

            for blob_id in sorted(candidate_blob_ids):
                purged_blobs += db.execute(
                    "DELETE FROM blobs WHERE id=? "
                    "AND NOT EXISTS (SELECT 1 FROM revisions WHERE blob_id=?) "
                    "AND NOT EXISTS (SELECT 1 FROM head_index WHERE blob_id=?)",
                    (blob_id, blob_id, blob_id),
                ).rowcount

            db.execute("DELETE FROM tags WHERE id NOT IN (SELECT tag_id FROM head_tags)")

            existing_fts = {
                row[0]
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' "
                    "AND name IN ('head_fts', 'head_fts_stem', 'head_fts_prose', 'revision_fts')"
                ).fetchall()
            }
            for table in ("head_fts", "head_fts_stem", "head_fts_prose", "revision_fts"):
                if table in existing_fts:
                    db.execute(f"INSERT INTO {table}({table}) VALUES('rebuild')")

            self._bump_generation(db)

        did_vacuum = False
        if vacuum and purged_memories > 0:
            try:
                with closing(self._connect()) as db:
                    db.execute("PRAGMA secure_delete = ON")
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    db.execute("VACUUM")
                    db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                did_vacuum = True
            except sqlite3.Error as error:
                raise StorageIntegrityError("storage operation failed") from error

        return PurgeReport(
            purged_memories=purged_memories,
            purged_revisions=purged_revisions,
            purged_blobs=purged_blobs,
            purged_references=purged_references,
            purged_receipts=purged_receipts,
            purged_outbox=purged_outbox,
            vacuumed=did_vacuum,
        )

    def get(self, scope: Scope, memory_id: str, revision_id: str | None = None) -> MemoryView:
        db = None
        try:
            db = self._connect()
            with closing(db):
                db.execute("BEGIN")
                head, _ = self._head(db, scope, memory_id)
                selected = revision_id or head
                row = db.execute("SELECT r.revision_id,r.parent_revision_id,b.body,r.kind,r.tags_json,r.source_uri,r.snapshot,r.created_at FROM revisions r JOIN blobs b ON b.id=r.blob_id WHERE r.namespace=? AND r.actor=? AND r.memory_id=? AND r.revision_id=?", (scope.namespace, scope.actor, memory_id, selected)).fetchone()
                if row is None:
                    raise MemoryNotFound("memory not found")
                references = self._references(db, scope, memory_id, (selected,)).get(selected, ())
                result = MemoryView(memory_id, row[0], row[1], bytes(row[2]).decode("utf-8"), row[3], tuple(json.loads(row[4])), row[5], row[6], row[7], head, references)
                db.commit()
                return result
        except NexusError:
            raise
        except (sqlite3.Error, UnicodeError, ValueError) as error:
            raise StorageIntegrityError("storage operation failed") from error

    @staticmethod
    def _fingerprint(scope: Scope, query: SearchQuery, repository_id: str | None = None) -> str:
        """Every eligibility argument enters the fingerprint, or page two answers a different question.

        ``repository`` enters **resolved**, not literal: two processes in one scope bound to
        different repositories both send ``"bound"``, and a literal fingerprint would let each
        accept the other's cursor and page across a different repository's evidence with a
        well-formed ``(rank, seq)``. Under ``"any"`` — and under absence, which is identical to
        it — the result set does not depend on the binding, so neither does this payload, and
        the two continue to fingerprint alike. The identity is only ever hashed, never carried.
        """
        payload = {
            "namespace": scope.namespace, "actor": scope.actor, "query": query.query,
            "advanced": query.advanced, "tags_all": list(query.tags_all),
            "tags_any": list(query.tags_any), "kinds": list(query.kinds),
            "repository": ["bound", repository_id] if query.repository == REPOSITORY_BOUND else None,
            "reference_paths": list(query.reference_paths or ()),
            "reference_path_prefix": query.reference_path_prefix,
            "reference_commits": list(query.reference_commits or ()),
        }
        # Schema-4 servers may share a store across this tokenizer correction.
        # Older literal cursors page across a different match set for these terms.
        if not query.advanced and any(unicodedata.category(ch) in _MARKS_AND_PRIVATE_USE for ch in query.query or ""):
            payload["literal_tokenization"] = 2
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _encode_cursor(payload: dict) -> str:
        return base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode()).decode()

    @staticmethod
    def _decode_cursor(token: str) -> dict:
        try:
            decoded = json.loads(base64.urlsafe_b64decode(token.encode()))
        except (ValueError, TypeError, binascii.Error) as error:
            raise CursorExpired("cursor is not valid for this search") from error
        if not isinstance(decoded, dict):
            raise CursorExpired("cursor is not valid for this search")
        return decoded

    @staticmethod
    def _cursor_position(payload: dict, message: str) -> tuple[float, int]:
        """The ``(rank, seq)`` a cursor carries, established as numbers before anything uses them.

        A cursor is caller-supplied text, so its decoded fields are untrusted JSON of any
        type. They used to reach SQLite as bind parameters and nothing else, where a string
        rank compared false and returned a wrong page quietly. B3 §1 orders the browse page
        on ``h.durable_seq`` and so negates ``rank`` in Python to recover it -- and ``-"x"``
        is a ``TypeError``, which is not a ``NexusError`` and not in ``search``'s except
        clause, so a hand-edited rank left the storage layer as ``internal_error``. A
        malformed cursor is a cursor-domain fault; it is answered here, in the same terms as
        an expired one, before any arithmetic sees the value.

        ``bool`` is excluded deliberately. It is a subclass of ``int``, so ``rank: true``
        would otherwise negate to ``-1`` and silently page from the wrong position.

        Being a number is necessary and not sufficient: the value has to be one SQLite can
        bind and compare. JSON's integers are unbounded and ``json.loads`` accepts
        ``Infinity`` and ``NaN``, so a decoded field can be numeric and still fail or
        mislead downstream. ``10**100`` raises ``OverflowError`` at bind time -- the same
        ``internal_error`` route the type check closed. A non-finite rank binds without
        complaint and pages wrongly in silence: ``-Infinity`` negates to ``+Infinity``, which
        no ``durable_seq`` exceeds, so the caller is handed page one again under a cursor
        that promised the next page, while ``Infinity`` and ``NaN`` compare false against
        every row and end the walk early. Both are answered here, in the cursor's domain.
        """
        try:
            rank, seq = payload["rank"], payload["seq"]
        except KeyError as error:
            raise CursorExpired(message) from error
        if isinstance(rank, bool) or not isinstance(rank, (int, float)):
            raise CursorExpired(message)
        if isinstance(seq, bool) or not isinstance(seq, int):
            raise CursorExpired(message)
        if isinstance(rank, float):
            if not math.isfinite(rank):
                raise CursorExpired(message)
        elif not -_SQLITE_INTEGER_MAX <= rank <= _SQLITE_INTEGER_MAX:
            raise CursorExpired(message)
        if not _SQLITE_INTEGER_MIN <= seq <= _SQLITE_INTEGER_MAX:
            raise CursorExpired(message)
        return rank, seq

    @staticmethod
    def _history_cursor_position(payload: dict, message: str) -> tuple[str, str]:
        """The ``(created_at, revision_id)`` a history cursor carries, established as text first.

        B3 §5 recorded this path as a separate defect and left it. ``history`` read both
        fields straight out of the decoded payload, and a cursor is caller-supplied text
        whose fields are untrusted JSON of any type. Three faults followed, none of them the
        cursor-domain error the contract documents. An absent field raised ``KeyError``,
        which is not a ``NexusError`` and is not in ``history``'s except clause, so it left
        storage as ``internal_error``. A container raised ``sqlite3.ProgrammingError``, and a
        string SQLite cannot encode -- a lone surrogate survives ``json.loads`` -- raised
        ``UnicodeEncodeError``; both *are* in that clause and were reported as ``storage
        operation failed``, blaming storage for a caller's cursor.

        The third is the quiet one, and the reason a type check is not cosmetic here. Both
        columns are ``TEXT``, and SQLite orders every number before every string, so
        ``created_at: 0`` compares false against every row: the caller is handed an empty
        page under a cursor that promised the next one, with no error raised anywhere.
        Requiring ``str`` closes it, and excludes ``bool`` and the numeric types by the same
        check rather than by a separate one.

        Unlike ``_cursor_position`` this needs no range bound. Nothing here reaches
        arithmetic -- both fields are bind parameters and nothing else -- and the transport
        caps a cursor at 4096 characters, so the only value a correctly typed field can hold
        that SQLite cannot carry is one it cannot encode.
        """
        try:
            created_at, revision_id = payload["created_at"], payload["revision_id"]
        except KeyError as error:
            raise CursorExpired(message) from error
        for value in (created_at, revision_id):
            if not isinstance(value, str):
                raise CursorExpired(message)
            try:
                value.encode()
            except UnicodeEncodeError as error:
                raise CursorExpired(message) from error
        return created_at, revision_id

    # The correlation that ties an evidence row to the head revision already selected.
    # ``revision_id`` is part of it, not decoration: without it the predicate would match a
    # reference any revision of the memory ever carried, and B2b §4 is head revisions only.
    REFERENCE_CORRELATION = (
        "r.namespace=h.namespace AND r.actor=h.actor"
        " AND r.memory_id=h.memory_id AND r.revision_id=h.revision_id"
    )

    @staticmethod
    def _path_prefix_clause(prefix: str) -> tuple[str, list]:
        """A segment-aligned prefix as a byte range, never as a pattern.

        ``LIKE`` would fold ASCII case and read ``%`` and ``_`` as wildcards; ``GLOB`` would
        read ``*``, ``?`` and ``[...]``. A BINARY comparison against ``[prefix + "/", prefix +
        "0")`` is segment-aligned by construction — ``/`` is 0x2F and ``0`` is 0x30, so exactly
        the paths whose next byte is a separator fall inside it — and it is sargable, which a
        leading-wildcard pattern is not. The exact path is the separate equality.
        """
        return "r.path=? OR (r.path>=? AND r.path<?)", [prefix, prefix + "/", prefix + "0"]

    @staticmethod
    def _reference_conditions(query: SearchQuery, repository_id: str | None) -> tuple[list[str], list]:
        """The conditions one reference row must satisfy, in the order their parameters bind."""
        conditions: list[str] = []
        parameters: list = []
        if query.repository == REPOSITORY_BOUND:
            conditions.append("AND r.repository_id=?")
            parameters.append(repository_id)
        paths = query.reference_paths or ()
        prefix = query.reference_path_prefix
        if paths or prefix is not None:
            # Both ask the same question of the same column, so they are alternatives to each
            # other while every other argument conjoins. B2b §4 calls this out as the one
            # deliberate exception, because it is a surprise otherwise.
            alternatives: list[str] = []
            if paths:
                alternatives.append(f"r.path IN ({','.join('?' * len(paths))})")
                parameters.extend(paths)
            if prefix is not None:
                clause, prefix_parameters = SQLiteRepository._path_prefix_clause(prefix)
                alternatives.append(clause)
                parameters.extend(prefix_parameters)
            conditions.append("AND (" + " OR ".join(alternatives) + ")")
        commits = query.reference_commits or ()
        if commits:
            conditions.append(f"AND r.commit_oid IN ({','.join('?' * len(commits))})")
            parameters.extend(commits)
        return conditions, parameters

    @staticmethod
    def _reference_filter(query: SearchQuery, repository_id: str | None) -> tuple[str, list]:
        """One EXISTS over ``revision_references``, correlated to the selected head revision.

        Existence, not a join: a memory whose three references all match appears once, and the
        ``(rank, seq)`` keyset stays a keyset. Every condition sits inside a **single**
        subquery over a single row, which is what makes "a.py at commit X" mean what it reads
        like rather than "a.py somewhere and X somewhere".
        """
        conditions, parameters = SQLiteRepository._reference_conditions(query, repository_id)
        if not conditions:
            return "", []
        clause = (
            "AND EXISTS(SELECT 1 FROM revision_references r WHERE "
            + SQLiteRepository.REFERENCE_CORRELATION + " " + " ".join(conditions) + ")"
        )
        return clause, parameters

    def _filters(self, query: SearchQuery, repository_id: str | None = None) -> tuple[str, list]:
        clauses: list[str] = []
        parameters: list = []
        if query.kinds:
            clauses.append(f"AND h.kind IN ({','.join('?' * len(query.kinds))})")
            parameters.extend(query.kinds)
        if query.tags_all:
            placeholders = ",".join("?" * len(query.tags_all))
            clauses.append(
                "AND (SELECT count(DISTINCT t.tag) FROM head_tags ht JOIN tags t ON t.id=ht.tag_id"
                f" WHERE ht.seq=h.seq AND t.tag IN ({placeholders})) = ?"
            )
            parameters.extend(query.tags_all)
            parameters.append(len(query.tags_all))
        if query.tags_any:
            placeholders = ",".join("?" * len(query.tags_any))
            clauses.append(
                "AND EXISTS(SELECT 1 FROM head_tags ht JOIN tags t ON t.id=ht.tag_id"
                f" WHERE ht.seq=h.seq AND t.tag IN ({placeholders}))"
            )
            parameters.extend(query.tags_any)
        reference_clause, reference_parameters = self._reference_filter(query, repository_id)
        if reference_clause:
            clauses.append(reference_clause)
            parameters.extend(reference_parameters)
        return " ".join(clauses), parameters

    @staticmethod
    def _literal_expression(text: str) -> str | None:
        # Preserve combining marks with their base, so SQLite gets the same spelling
        # on lookup that its tokenizer saw on insert. unicode61 also indexes private
        # use characters. Separators keep independent query terms disjunctive.
        words = "".join(
            char if char.isalnum() or char == "_" or unicodedata.category(char) in _MARKS_AND_PRIVATE_USE else " "
            for char in text
        ).split()
        return " OR ".join(f'"{word}"' for word in words) or None

    @staticmethod
    def _match_expression(query: SearchQuery) -> str | None:
        """Literal mode means FTS operators are inert, not that the text must appear verbatim.

        Quoting the whole query as one phrase made every multi-word natural-language
        query a contiguous-phrase search: "append only ledger" could not match "the
        ledger is append-only". Each token is quoted individually instead and combined
        disjunctively, leaving BM25 to rank; a caller who wants a phrase asks for one
        with advanced mode. Returns None when the text contains no indexable token.
        """
        if query.advanced:
            return query.query or ""
        return SQLiteRepository._literal_expression(query.query or "")

    def _match_legs(self, query: SearchQuery, expression: str) -> list[tuple[str, str]]:
        """Which index or indexes this profile matches against, and with what expression.

        ``exact`` and ``stem`` are one leg over ``head_fts``; the profile difference lives
        entirely in that table's tokenizer. ``dual`` adds a stemmed leg over the same
        bodies. ``split`` adds a stemmed leg that only ever sees prose, and sends it only
        the prose-shaped query tokens, so an identifier never reaches the stemmer from
        either side. Advanced queries take the exact leg alone: an FTS5 expression cannot
        be token-filtered without reinterpreting the caller's syntax.
        """
        if self.index_profile in ("exact", "stem"):
            return [("head_fts", expression)]
        if self.index_profile == "dual":
            return [("head_fts", expression), ("head_fts_stem", expression)]
        legs = [("head_fts", expression)]
        if query.advanced:
            return legs
        prose = self._literal_expression(_prose_text(query.query or ""))
        if prose:
            legs.append(("head_fts_prose", prose))
        return legs

    @staticmethod
    def _validate_match_expression(expression: str) -> None:
        """Establish query validity by executing it in isolation.

        FTS5 reports malformed queries as OperationalError with several different message
        shapes ('fts5: syntax error near', 'unterminated string'), so matching on message
        text is version-fragile. Running the expression against an empty in-memory index
        separates a caller's bad query from a genuine storage failure without guessing.
        """
        probe = None
        try:
            probe = sqlite3.connect(":memory:")
            probe.execute("CREATE VIRTUAL TABLE probe USING fts5(body)")
            probe.execute("SELECT rowid FROM probe WHERE probe MATCH ?", (expression,)).fetchall()
        except sqlite3.OperationalError as error:
            raise InvalidQuery("search query is not valid") from error
        finally:
            if probe is not None:
                probe.close()

    @staticmethod
    def _reasons(query: SearchQuery) -> tuple[str, ...]:
        reasons: list[str] = []
        if query.query:
            reasons.append("body_terms")
        if query.tags_all:
            reasons.append("tags_all")
        if query.tags_any:
            reasons.append("tags_any")
        if query.kinds:
            reasons.append("kind")
        if SQLiteRepository._restricts_references(query):
            reasons.append("references")
        return tuple(reasons) or ("recent",)

    @staticmethod
    def _restricts_references(query: SearchQuery) -> bool:
        """Only a *restricting* argument earns a reason, matching _reasons' truthiness test.

        An empty list and an absent argument are the same query, so they must produce the same
        match_reasons as well as the same rows and the same cursor.
        """
        return bool(
            query.repository == REPOSITORY_BOUND
            or query.reference_paths
            or query.reference_path_prefix is not None
            or query.reference_commits
        )

    def _browse_statement(self, inner: str, after: tuple[float, int] | None) -> tuple[str, list]:
        """The recency page, ordered on the indexed column rather than on the negated alias.

        ``head_index_recent`` is ``(namespace, actor, durable_seq DESC)``. The form this
        replaced wrapped the select and ordered by ``rank``, which is ``-h.durable_seq``:
        an expression the index cannot answer, so SQLite sorted every eligible row in the
        scope to return one page of twenty. Ordering on ``h.durable_seq DESC`` directly
        lets the walk stop at the limit. ``h.seq`` stays as the tiebreak and must stay
        **ASC** — within one ``durable_seq`` the index carries rowid ascending, so ``DESC``
        reintroduces the sort. Measured in B3 §1.

        The cursor predicate is two halves doing different jobs. ``durable_seq <= ?`` is the
        half the index can use: it becomes a range constraint and the seek starts at the
        cursor rather than at the top of the scope. The disjunction resolves the tie that
        bound admits, on rows already arrived at. Written as the disjunction alone — the
        direct translation of the wrapper's predicate, and the obvious way to write it — it
        is not a range constraint at all and every deep page pays for the whole prefix
        ahead of it, which page two is too shallow to show. B3 §2.

        ``tests/core/ordering_control.py`` retains the wrapper form and
        ``test_candidate_ordering.py`` differentially tests this against it.
        """
        if after is None:
            return inner + " ORDER BY h.durable_seq DESC, h.seq LIMIT ?", []
        return (
            inner + " AND h.durable_seq <= ? AND (h.durable_seq < ? OR h.seq > ?)"
                    " ORDER BY h.durable_seq DESC, h.seq LIMIT ?",
            [-after[0], -after[0], after[1]],
        )

    def _ranked_statement(self, inner: str, after: tuple[float, int] | None) -> tuple[str, list]:
        """The lexical page, ordered by ``bm25`` through the wrapper.

        ``rank`` here is a score computed per row, not a column any index carries, and the
        multi-leg form is already a ``GROUP BY`` over a union — so the sort is not
        avoidable by ordering differently, and B3 does not touch this path.
        """
        statement = f"SELECT * FROM ({inner})"
        if after is None:
            return statement + " ORDER BY rank, seq LIMIT ?", []
        return (
            statement + " WHERE (rank > ?) OR (rank = ? AND seq > ?) ORDER BY rank, seq LIMIT ?",
            [after[0], after[0], after[1]],
        )

    @classmethod
    def _excerpt_sql(cls, table: str) -> str:
        # FTS5 limits snippets in tokens. A single token can fill the entire body.
        # If the context is too long, start again at the match before clipping.
        context = f"snippet({table},0,'','','…',16)"
        match = f"snippet({table},0,'','','…',1)"
        return (f"substr(CASE WHEN length({context}) <= {cls.EXCERPT_LIMIT} THEN {context}"
                f" ELSE {match} END,1,{cls.EXCERPT_LIMIT})")

    def _candidates(self, scope: Scope, query: SearchQuery, repository_id: str | None,
                    exclude_memory_id: str | None = None) -> "tuple[str, list, bool] | None":
        """The unordered, unpaged candidate statement for a query, or None if it matches nothing."""
        filters, filter_parameters = self._filters(query, repository_id)
        if exclude_memory_id is not None:
            filters += " AND h.memory_id <> ?"
            filter_parameters = [*filter_parameters, exclude_memory_id]
        # The authoritative join is mandatory: external content does not self-synchronise,
        # and every eligibility filter is applied before the limit, never after.
        authority = (
            " JOIN memories m ON m.namespace=h.namespace AND m.actor=h.actor AND m.memory_id=h.memory_id"
            " WHERE h.namespace=? AND h.actor=? AND m.tombstoned=0 AND m.current_revision_id=h.revision_id "
        )
        if query.query:
            expression = self._match_expression(query)
            if expression is None:
                return None
            self._validate_match_expression(expression)
            legs = self._match_legs(query, expression)
            leg_sql = []
            parameters: list = []
            for table, leg_expression in legs:
                leg_sql.append(
                    "SELECT h.seq AS seq,h.memory_id,h.revision_id,h.kind,h.tags_json,h.created_at,"
                    f"h.has_parent,bm25({table}) AS rank,"
                    f"{self._excerpt_sql(table)} AS excerpt"
                    f" FROM {table} JOIN head_index h ON h.seq={table}.rowid"
                    + authority + f"AND {table} MATCH ? " + filters
                )
                parameters.extend([scope.namespace, scope.actor, leg_expression, *filter_parameters])
            if len(leg_sql) == 1:
                inner = leg_sql[0]
            else:
                # One row per memory, keeping its best leg. BM25 scores from two indexes
                # are computed over different corpus statistics, so best-of is a stated
                # heuristic, not a principled combination — it is recorded as such.
                inner = (
                    "SELECT seq,memory_id,revision_id,kind,tags_json,created_at,has_parent,"
                    "MIN(rank) AS rank,excerpt FROM (" + " UNION ALL ".join(leg_sql) + ") GROUP BY seq"
                )
            return inner, parameters, False
        inner = (
            "SELECT h.seq AS seq,h.memory_id,h.revision_id,h.kind,h.tags_json,h.created_at,"
            "h.has_parent,-h.durable_seq AS rank,"
            f"substr(CAST(b.body AS TEXT),1,{self.EXCERPT_LIMIT}) AS excerpt"
            " FROM head_index h JOIN blobs b ON b.id=h.blob_id"
            + authority + filters
        )
        return inner, [scope.namespace, scope.actor, *filter_parameters], True

    def count_matches(self, scope: Scope, query: SearchQuery, repository_id: str | None = None,
                      exclude_memory_id: str | None = None) -> int:
        """How many memories a search would return across every page, cursor ignored."""
        db = None
        try:
            db = self._connect()
            with closing(db):
                db.execute("BEGIN")
                plan = self._candidates(scope, query, repository_id, exclude_memory_id)
                if plan is None:
                    db.commit()
                    return 0
                inner, parameters, _ = plan
                total = db.execute(f"SELECT count(*) FROM ({inner})", parameters).fetchone()[0]
                db.commit()
                return total
        except NexusError:
            raise
        except (sqlite3.Error, UnicodeError, ValueError) as error:
            raise StorageIntegrityError("storage operation failed") from error

    def search(self, scope: Scope, query: SearchQuery, repository_id: str | None = None,
               exclude_memory_id: str | None = None) -> SearchPage:
        """``repository_id`` is the identity the *service* resolved for ``repository: "bound"``.

        Storage never reads a binding and never learns one from a tool call: it is handed the
        already-resolved identity, or None, and an unbound process never reaches here because
        the service raises repository_unbound ahead of any cursor check.
        """
        db = None
        try:
            db = self._connect()
            with closing(db):
                db.execute("BEGIN")  # one read snapshot for generation, index and authority
                generation = self._generation(db)
                fingerprint = self._fingerprint(scope, query, repository_id)
                if exclude_memory_id is not None:  # unchanged for every existing caller
                    fingerprint = hashlib.sha256(f"{fingerprint}|exclude|{exclude_memory_id}".encode()).hexdigest()
                after: tuple[float, int] | None = None
                browse = False  # the recency branch orders on head_index_recent directly
                if query.cursor is not None:
                    payload = self._decode_cursor(query.cursor)
                    if payload.get("fingerprint") != fingerprint or payload.get("generation") != generation:
                        raise CursorExpired("cursor is not valid for this search")
                    after = self._cursor_position(payload, "cursor is not valid for this search")

                plan = self._candidates(scope, query, repository_id, exclude_memory_id)
                if plan is None:  # no indexable token: match nothing, never everything
                    db.commit()
                    return SearchPage(hits=(), cursor=None, generation=generation)
                inner, parameters, browse = plan

                order = self._browse_statement if browse else self._ranked_statement
                statement, cursor_parameters = order(inner, after)
                parameters.extend(cursor_parameters)
                parameters.append(query.limit + 1)

                rows = db.execute(statement, parameters).fetchall()

                more = len(rows) > query.limit
                rows = rows[: query.limit]
                reasons = self._reasons(query)
                evidence = self._hit_references(db, scope, [(row[1], row[2]) for row in rows])
                hits = tuple(
                    SearchHit(
                        memory_id=row[1], revision_id=row[2], kind=row[3],
                        tags=tuple(json.loads(row[4])), created_at=row[5],
                        excerpt=row[8], lexical_rank=row[7] if query.query else None,
                        match_reasons=reasons, has_earlier_revisions=bool(row[6]),
                        references=evidence.get((row[1], row[2]), ()),
                    )
                    for row in rows
                )
                cursor = None
                if more and rows:
                    cursor = self._encode_cursor({
                        "fingerprint": fingerprint, "generation": generation,
                        "rank": rows[-1][7], "seq": rows[-1][0],
                    })
                db.commit()
                return SearchPage(hits=hits, cursor=cursor, generation=generation)
        except NexusError:
            raise
        except (sqlite3.Error, UnicodeError, ValueError) as error:
            raise StorageIntegrityError("storage operation failed") from error

    def search_history(self, scope: Scope, query: SearchQuery) -> tuple[RevisionHit, ...]:
        """Candidate generation over non-head revisions — the T2 second channel.

        Eligibility is enforced inside the statement, never after it: the authoritative
        join to ``memories`` drops tombstoned rows, and ``current_revision_id<>x.revision_id``
        drops anything that is now the head. A row that a caller would have filtered out
        therefore never occupies one of that caller's hit slots, which is what makes a
        limit on this channel mean what it says.

        Returns nothing under the ``none`` history profile, where no such index exists.
        """
        if self.history_profile == "none":
            return ()
        db = None
        try:
            db = self._connect()
            with closing(db):
                db.execute("BEGIN")
                expression = self._match_expression(query)
                if expression is None:  # no indexable token: match nothing, never everything
                    db.commit()
                    return ()
                self._validate_match_expression(expression)
                rows = db.execute(
                    "SELECT x.memory_id,x.revision_id,m.current_revision_id,x.kind,x.tags_json,"
                    "x.created_at,bm25(revision_fts) AS rank,"
                    f"{self._excerpt_sql('revision_fts')} AS excerpt"
                    " FROM revision_fts JOIN revision_index x ON x.seq=revision_fts.rowid"
                    " JOIN memories m ON m.namespace=x.namespace AND m.actor=x.actor"
                    "   AND m.memory_id=x.memory_id"
                    " WHERE x.namespace=? AND x.actor=? AND m.tombstoned=0"
                    "   AND m.current_revision_id<>x.revision_id AND revision_fts MATCH ?"
                    " ORDER BY rank, x.seq LIMIT ?",
                    (scope.namespace, scope.actor, expression, query.limit),
                ).fetchall()
                hits = tuple(
                    RevisionHit(
                        memory_id=row[0], revision_id=row[1], current_revision_id=row[2],
                        kind=row[3], tags=tuple(json.loads(row[4])), created_at=row[5],
                        excerpt=row[7], lexical_rank=row[6],
                    )
                    for row in rows
                )
                db.commit()
                return hits
        except NexusError:
            raise
        except (sqlite3.Error, UnicodeError, ValueError) as error:
            raise StorageIntegrityError("storage operation failed") from error

    def history(self, scope: Scope, memory_id: str, limit: int, cursor: str | None = None) -> HistoryPage:
        db = None
        try:
            db = self._connect()
            with closing(db):
                db.execute("BEGIN")
                head, _ = self._head(db, scope, memory_id)  # excludes forgotten memories
                fingerprint = hashlib.sha256(
                    json.dumps([scope.namespace, scope.actor, memory_id], separators=(",", ":")).encode()
                ).hexdigest()
                after = None
                if cursor is not None:
                    payload = self._decode_cursor(cursor)
                    if payload.get("fingerprint") != fingerprint:
                        raise CursorExpired("cursor is not valid for this history")
                    after = self._history_cursor_position(payload, "cursor is not valid for this history")

                statement = (
                    "SELECT revision_id,parent_revision_id,kind,created_at FROM revisions"
                    " WHERE namespace=? AND actor=? AND memory_id=?"
                )
                parameters: list = [scope.namespace, scope.actor, memory_id]
                if after is not None:
                    statement += " AND ((created_at < ?) OR (created_at = ? AND revision_id < ?))"
                    parameters.extend([after[0], after[0], after[1]])
                statement += " ORDER BY created_at DESC, revision_id DESC LIMIT ?"
                parameters.append(limit + 1)

                rows = db.execute(statement, parameters).fetchall()
                more = len(rows) > limit
                rows = rows[:limit]
                entries = tuple(
                    RevisionEntry(revision_id=row[0], parent_revision_id=row[1], kind=row[2],
                                  created_at=row[3], is_current=row[0] == head)
                    for row in rows
                )
                next_cursor = None
                if more and rows:
                    next_cursor = self._encode_cursor(
                        {"fingerprint": fingerprint, "created_at": rows[-1][3], "revision_id": rows[-1][0]}
                    )
                db.commit()
                return HistoryPage(memory_id=memory_id, entries=entries, cursor=next_cursor)
        except NexusError:
            raise
        except (sqlite3.Error, UnicodeError, ValueError) as error:
            raise StorageIntegrityError("storage operation failed") from error

    def spaces(self, scope: Scope) -> tuple[SpaceSummary, ...]:
        """Spaces in use by live memories, read from authoritative current revisions.

        Read from revisions rather than head_index so a pending projection cannot hide a space
        or keep a forgotten one alive. Ordered by most recent write, then name.
        """
        db = None
        try:
            db = self._connect()
            with closing(db):
                db.execute("BEGIN")
                rows = db.execute(
                    "SELECT r.tags_json,r.created_at FROM memories m JOIN revisions r"
                    " ON r.namespace=m.namespace AND r.actor=m.actor AND r.memory_id=m.memory_id"
                    " AND r.revision_id=m.current_revision_id"
                    " WHERE m.namespace=? AND m.actor=? AND m.tombstoned=0",
                    (scope.namespace, scope.actor),
                ).fetchall()
                db.commit()
        except sqlite3.Error as error:
            raise StorageIntegrityError("storage operation failed") from error
        counts: dict[str, list] = {}
        for tags_json, created_at in rows:
            try:
                names = spaces_of(tuple(json.loads(tags_json)))
            except (ValueError, TypeError):
                continue
            # A memory tagged directly with two spaces counts in both, as the space filter in
            # search finds it in both; malformed space/ tags from before spaces count in none.
            for name in dict.fromkeys(names):
                entry = counts.setdefault(name, [0, created_at])
                entry[0] += 1
                entry[1] = max(entry[1], created_at)
        ordered = sorted(counts.items(), key=lambda item: (item[1][1], item[0]), reverse=True)
        return tuple(SpaceSummary(name, count, latest) for name, (count, latest) in ordered)

    def status(self, scope: Scope) -> StoreStatus:
        db = None
        try:
            db = self._connect()
            with closing(db):
                db.execute("BEGIN")
                active, forgotten = db.execute(
                    "SELECT coalesce(sum(tombstoned=0),0),coalesce(sum(tombstoned=1),0) FROM memories WHERE namespace=? AND actor=?",
                    (scope.namespace, scope.actor),
                ).fetchone()
                revisions = db.execute("SELECT count(*) FROM revisions WHERE namespace=? AND actor=?", (scope.namespace, scope.actor)).fetchone()[0]
                pending, latest = db.execute(
                    "SELECT count(*),coalesce(max(durable_seq),0) FROM outbox WHERE namespace=? AND actor=?",
                    (scope.namespace, scope.actor),
                ).fetchone()
                result = StoreStatus(
                    "sqlite-wal-full", "available", "available", "unavailable", self._target_schema_version,
                    sqlite3.sqlite_version, active, forgotten, revisions, pending, latest,
                )
                db.commit()
                return result
        except sqlite3.Error as error:
            raise StorageIntegrityError("storage operation failed") from error
