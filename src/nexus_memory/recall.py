"""Corpus-grounded recall gating and batched HEAD-staleness checks.

This module intentionally avoids importing ``mcp`` or ``pydantic`` at module load time
so host prompt hooks pay minimal startup latency.
"""
from __future__ import annotations

import math
import os
import re
import sqlite3
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import quote

from nexus_memory.domain.models import (
    SUPPORTED_MODES,
    RepositoryBinding,
    SearchHit,
    SearchQuery,
)
from nexus_memory.lexical import is_code_shaped

if TYPE_CHECKING:
    from nexus_memory.memory import MemoryService

_WORDS = re.compile(r"\w+(?:[./_-]\w+)*", re.UNICODE)
_TOKEN_RE = re.compile(r"\w+", re.UNICODE)
_SIG_SPLIT = re.compile(r"[()\[\]{}:,;]+")
_ALNUM_ENTITY_RE = re.compile(r"^(?:[a-z]+\d+|\d+[a-z]+)$")
_PATH_EXTENSIONS = frozenset({
    ".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs",
    ".rs", ".go", ".md", ".json", ".sql", ".yml", ".yaml", ".toml", ".sh",
})
_PUNCT_STRIP = "`'\"()[]{}<>.,;:!?“”‘’"
_IGNORED_ABBREVS = frozenset({"e.g", "i.e"})

_STOPWORDS = frozenset(
    """
    a about above after again against all am an and any are as at be because been before
    being below between both but by can could did do does doing down during each few for
    from further had has have having he her here hers herself him himself his how i if in
    into is it its itself just me more most my myself no nor not now of off on once only or
    other our ours ourselves out over own same she should so some such than that the their
    theirs them themselves then there these they this those through to too under until up
    very was we were what when where which while who whom why will with would you your yours
    yourself yourselves yes okay ok please help explain tell want need find search look
    use using project code memory nexus codex antigravity
    avec cette dans des est faire les mais mon nous oui par pas pour que qui sur une vous
    """.split()
)

# Calibrated two-stage abstention thresholds for non-trivial corpora (N >= 6).
_TINY_CORPUS_LIMIT = 6
_MIN_BM25_MULTI = 1.2
_MIN_BM25_SINGLE = 1.0
_MIN_IDF_SUM = 2.6
_MIN_MAX_IDF = 1.0
_MIN_SINGLE_IDF = 1.5
_SINGLE_TERM_DF_RATIO = 0.05
_SINGLE_TERM_DF_FLOOR = 3
_STRONG_PROSE_MIN_TERMS = 4
_STRONG_PROSE_MIN_BM25 = 4.0
_STRONG_PROSE_IDF_MULTIPLIER = 2.9
_TAIL_PRUNE_RATIO = 0.5
_MAX_QUERY_TERMS = 48
_MAX_QUERY_BYTES = 1024


def _is_path_selector(selector: str) -> bool:
    return "/" in selector or "\\" in selector or any(selector.endswith(ext) for ext in _PATH_EXTENSIONS)


def extract_terms(prompt: str) -> tuple[list[str], list[str]]:
    """Extract deduplicated ``(code_selectors, prose_terms)`` from a user prompt.

    ``code_selectors`` preserves paths, snake_case, camelCase, and alphanumeric IDs as
    detected by :func:`nexus_memory.lexical.is_code_shaped`. ``prose_terms`` contains
    lowercased non-stopword tokens of length 3..64.
    """
    if not prompt or not prompt.strip():
        return [], []

    code_selectors: list[str] = []
    seen_selectors: set[str] = set()
    prose_terms: list[str] = []
    seen_prose: set[str] = set()

    def _add_selector(raw: str) -> None:
        key = raw.casefold()
        if key not in seen_selectors:
            seen_selectors.add(key)
            code_selectors.append(key)

    def _add_prose(raw: str) -> None:
        key = raw.casefold()
        if (
            3 <= len(key) <= 64
            and key not in _STOPWORDS
            and not key.isdigit()
            and key not in seen_prose
        ):
            seen_prose.add(key)
            prose_terms.append(key)

    for raw_chunk in prompt.split():
        for chunk in _SIG_SPLIT.split(raw_chunk):
            cleaned = chunk.strip(_PUNCT_STRIP).rstrip(".")
            if not cleaned:
                continue
            # Handle key=value or flag=value assignments without losing code-shaped sides.
            sub_chunks = cleaned.split("=") if "=" in cleaned else [cleaned]
            chunk_handled_as_selector = False
            if len(sub_chunks) == 1:
                if (
                    2 <= len(cleaned) <= 64
                    and cleaned.casefold() not in _IGNORED_ABBREVS
                    and is_code_shaped(cleaned)
                ):
                    _add_selector(cleaned)
                    chunk_handled_as_selector = True

            if not chunk_handled_as_selector:
                for part in sub_chunks:
                    part_clean = part.strip(_PUNCT_STRIP).rstrip(".")
                    if (
                        2 <= len(part_clean) <= 64
                        and part_clean.casefold() not in _IGNORED_ABBREVS
                        and is_code_shaped(part_clean)
                    ):
                        _add_selector(part_clean)
                        continue
                    for word in _WORDS.findall(part):
                        if (
                            2 <= len(word) <= 64
                            and word.casefold() not in _IGNORED_ABBREVS
                            and is_code_shaped(word)
                        ):
                            _add_selector(word)
                        else:
                            _add_prose(word)

    # Remove any prose term that already duplicates a code selector.
    prose_terms = [term for term in prose_terms if term not in seen_selectors]
    return code_selectors, prose_terms


def _build_query_string(code_selectors: list[str], prose_terms: list[str]) -> str:
    """Assemble a bounded FTS5 query string, prioritizing selectors and head+tail terms."""
    # Keep all selectors (within budget), plus head and tail prose terms so padded
    # prompts never lose trailing keywords.
    remaining_slots = max(0, _MAX_QUERY_TERMS - len(code_selectors))
    if len(prose_terms) > remaining_slots and remaining_slots > 0:
        head_count = remaining_slots // 2
        tail_count = remaining_slots - head_count
        kept_prose = prose_terms[:head_count] + (prose_terms[-tail_count:] if tail_count else [])
    else:
        kept_prose = prose_terms[:remaining_slots]

    ordered = list(dict.fromkeys([*code_selectors, *kept_prose]))[:_MAX_QUERY_TERMS]
    selected: list[str] = []
    byte_size = 0
    char_size = 0
    for term in ordered:
        term_bytes = len(term.encode("utf-8", errors="ignore"))
        sep = 1 if selected else 0
        if byte_size + sep + term_bytes > _MAX_QUERY_BYTES or char_size + sep + len(term) > _MAX_QUERY_BYTES:
            break
        selected.append(term)
        byte_size += sep + term_bytes
        char_size += sep + len(term)
    return " ".join(selected)


def _tokenize_text(text: str) -> set[str]:
    tokens: set[str] = set()
    for word in _TOKEN_RE.findall(text.casefold()):
        tokens.add(word)
        if "_" in word:
            for part in word.split("_"):
                if part:
                    tokens.add(part)
    return tokens


def _hit_tokens(hit: SearchHit) -> set[str]:
    tokens = _tokenize_text(hit.excerpt)
    for tag in hit.tags:
        tokens.update(_tokenize_text(tag))
    for ref in hit.references:
        tokens.update(_tokenize_text(ref.path))
    return tokens


def _hit_matches_selector(hit: SearchHit, selector: str) -> bool:
    """Return True if ``selector`` matches the hit's excerpt, tags, or reference paths."""
    pattern = re.compile(r"(?<!\w)" + re.escape(selector) + r"(?!\w)", re.IGNORECASE)
    if pattern.search(hit.excerpt):
        return True
    for tag in hit.tags:
        tag_lower = tag.casefold()
        if selector == tag_lower or ("/" not in selector and selector in _tokenize_text(tag_lower)):
            return True
    for ref in hit.references:
        path_lower = ref.path.casefold()
        if (
            selector == path_lower
            or path_lower.endswith("/" + selector)
            or ("/" not in selector and selector in _tokenize_text(path_lower))
        ):
            return True
    return False


def _fts_phrase(term: str) -> str | None:
    """Format a query term as a safe FTS5 literal phrase, or None if non-indexable."""
    cleaned = term.replace('"', " ").strip()
    if not any(ch.isalnum() for ch in cleaned):
        return None
    return f'"{cleaned}"'


def _corpus_stats(service: MemoryService, terms: Sequence[str]) -> tuple[int | None, dict[str, int]]:
    """Read corpus size and term document frequencies from SQLite if available."""
    query_terms: list[tuple[str, str]] = []
    for term in dict.fromkeys(terms):
        phrase = _fts_phrase(term)
        if phrase is not None:
            query_terms.append((term, phrase))

    # A service that may not read the store file directly (v2's FencedSearch, whose every read goes
    # through the catalog's fence) supplies the same statistics itself.
    fenced = getattr(service, "corpus_stats", None)
    if callable(fenced):
        return fenced(query_terms)

    repo = getattr(service, "repository", None)
    db_path = getattr(repo, "path", None)
    if not isinstance(db_path, (str, Path)):
        return None, {}
    path_str = str(db_path)
    if not path_str or path_str == ":memory:" or not Path(path_str).exists():
        return None, {}

    uri = "file:" + quote(os.path.abspath(path_str), safe="/") + "?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=1.0)
        conn.execute("PRAGMA query_only = ON")
        subqueries = ["(SELECT count(*) FROM head_index)"]
        params: list[str] = []
        for _, phrase in query_terms:
            subqueries.append("(SELECT count(*) FROM head_fts WHERE head_fts MATCH ?)")
            params.append(phrase)
        row = conn.execute("SELECT " + ", ".join(subqueries), params).fetchone()
        if row is None:
            return None, {}
        corpus_size = int(row[0])
        df_map = {term: int(df) for (term, _), df in zip(query_terms, row[1:])}
        return corpus_size, df_map
    except (sqlite3.Error, OSError, ValueError):
        return None, {}
    finally:
        if conn is not None:
            conn.close()


def _idf(df: int, corpus_size: int) -> float:
    """Smooth Robertson-Sparck Jones BM25 IDF."""
    bounded_df = min(max(df, 0), corpus_size)
    return math.log(1.0 + (corpus_size - bounded_df + 0.5) / (bounded_df + 0.5))


def recall_shortlist(
    service: MemoryService,
    prompt: str,
    *,
    max_hits: int = 3,
) -> list[SearchHit] | None:
    """Return gated recall candidates, distinguishing no-hit (``None``) from abstention (``[]``)."""
    if max_hits <= 0:
        return []

    code_selectors, prose_terms = extract_terms(prompt)
    all_terms = list(dict.fromkeys([*code_selectors, *prose_terms]))
    if not all_terms:
        return None

    query_str = _build_query_string(code_selectors, prose_terms)
    if not query_str:
        return None

    fetch_limit = min(100, max(12, max_hits * 4))
    raw_hits = list(service.search(SearchQuery(query=query_str, limit=fetch_limit)).hits)
    if not raw_hits:
        return None

    # Compute hit-level matches first so we only query DF for terms that matched at least one hit.
    hit_analyses: list[tuple[SearchHit, list[str], list[str]]] = []
    matched_vocab: set[str] = set()
    for hit in raw_hits:
        tokens = _hit_tokens(hit)
        matched_sel = [sel for sel in code_selectors if _hit_matches_selector(hit, sel)]
        matched_prose = [term for term in prose_terms if term not in matched_sel and term in tokens]
        matched_all = list(dict.fromkeys([*matched_sel, *matched_prose]))
        matched_vocab.update(matched_all)
        hit_analyses.append((hit, matched_sel, matched_all))

    if not matched_vocab:
        return []

    corpus_size, df_map = _corpus_stats(service, sorted(matched_vocab))
    if corpus_size is None:
        # Graceful fallback for fake repositories in unit tests.
        effective_n = max(len(raw_hits) * 4, 10)
        fallback_df = {
            term: sum(1 for _, _, m_all in hit_analyses if term in m_all)
            for term in matched_vocab
        }
        is_tiny_corpus = False
    else:
        effective_n = max(corpus_size, 1)
        fallback_df = df_map
        is_tiny_corpus = corpus_size < _TINY_CORPUS_LIMIT

    total_content_terms = len(all_terms)
    path_selectors = {sel for sel in code_selectors if _is_path_selector(sel)}
    entity_selectors = {sel for sel in code_selectors if _ALNUM_ENTITY_RE.fullmatch(sel)}
    matched_selectors = {sel for _, m_sel, _ in hit_analyses for sel in m_sel}
    unmatched_entity_selectors = entity_selectors - matched_selectors

    admitted: list[tuple[SearchHit, bool]] = []

    for hit, matched_sel, matched_all in hit_analyses:
        if path_selectors:
            if any(sel in path_selectors for sel in matched_sel):
                admitted.append((hit, True))
            continue

        if matched_sel:
            admitted.append((hit, True))
            continue

        if code_selectors:
            # Do not fall back to generic prose when the prompt named an entity tag
            # (e.g. Cedar84/Pine54) that matched nothing in the store, or on tiny corpora.
            if unmatched_entity_selectors or is_tiny_corpus:
                continue
            matched_prose = [term for term in matched_all if term not in code_selectors]
            if len(matched_prose) >= _STRONG_PROSE_MIN_TERMS:
                bm25_mag = abs(hit.lexical_rank) if hit.lexical_rank is not None else None
                prose_idfs = [_idf(fallback_df.get(term, 0), effective_n) for term in matched_prose]
                min_idf_sum = _STRONG_PROSE_IDF_MULTIPLIER * _idf(1, effective_n)
                if (
                    (bm25_mag is None or bm25_mag >= _STRONG_PROSE_MIN_BM25)
                    and sum(prose_idfs) >= min_idf_sum
                ):
                    admitted.append((hit, False))
            continue

        if not matched_all:
            continue

        bm25_mag = abs(hit.lexical_rank) if hit.lexical_rank is not None else None
        idfs = [_idf(fallback_df.get(term, 0), effective_n) for term in matched_all]

        if len(matched_all) >= 2:
            if is_tiny_corpus:
                admitted.append((hit, False))
                continue
            bm25_ok = bm25_mag is None or bm25_mag >= _MIN_BM25_MULTI
            if bm25_ok and sum(idfs) >= _MIN_IDF_SUM and max(idfs) >= _MIN_MAX_IDF:
                admitted.append((hit, False))
        elif len(matched_all) == 1 and total_content_terms <= 2:
            if is_tiny_corpus:
                admitted.append((hit, False))
                continue
            term = matched_all[0]
            term_df = fallback_df.get(term, 0)
            term_idf = idfs[0]
            max_single_df = max(_SINGLE_TERM_DF_FLOOR, int(_SINGLE_TERM_DF_RATIO * effective_n))
            bm25_ok = bm25_mag is None or bm25_mag >= _MIN_BM25_SINGLE
            if term_df <= max_single_df and term_idf >= _MIN_SINGLE_IDF and bm25_ok:
                admitted.append((hit, False))

    if not admitted:
        return []

    # Only drop prose hits when an explicit entity selector (like Maple42) matched, or when
    # path selectors matched; generic new identifiers still allow stronger BM25 prose hits.
    if any(has_sel for _, has_sel in admitted) and (path_selectors or entity_selectors):
        shortlist = [hit for hit, has_sel in admitted if has_sel]
    else:
        shortlist = [hit for hit, _ in admitted]

    # Stage 2: Tail pruning and cap.
    ranks = [abs(hit.lexical_rank) for hit in shortlist if hit.lexical_rank is not None]
    top_mag = max(ranks, default=0.0)
    if top_mag > 1e-4:
        cutoff = _TAIL_PRUNE_RATIO * top_mag
        shortlist = [
            hit for hit in shortlist
            if hit.lexical_rank is None or abs(hit.lexical_rank) >= cutoff
        ]

    return shortlist[:max_hits]


def recall_candidates(
    service: MemoryService,
    prompt: str,
    *,
    max_hits: int = 3,
) -> list[SearchHit]:
    """Return admitted recall candidates for ``prompt`` (``[]`` on miss or abstention)."""
    return recall_shortlist(service, prompt, max_hits=max_hits) or []


def assess_hits_staleness(
    hits: Sequence[SearchHit],
    binding: RepositoryBinding | None,
    verifier: object | None,
    *,
    timeout: float = 0.15,
) -> dict[str, str]:
    """Batch-check HEAD staleness across unique paths in ``hits``.

    Calls ``verifier.check_paths_at_head(unique_paths, timeout=timeout)`` at most once
    and returns ``"current" | "stale" | "missing" | "unchecked"`` per ``memory_id``,
    failing open to ``"unchecked"`` when verification is unavailable or errors.
    """
    if not hits:
        return {}

    statuses: dict[str, str] = {hit.memory_id: "unchecked" for hit in hits}
    if binding is None or verifier is None:
        return statuses

    check_fn = getattr(verifier, "check_paths_at_head", None)
    if not callable(check_fn):
        return statuses

    unique_paths: list[str] = []
    seen_paths: set[str] = set()
    checkable_by_id: dict[str, list] = {}
    for hit in hits:
        refs = [
            ref for ref in hit.references
            if (
                ref.repository_id == binding.repository_id
                and ref.entry_type == "blob"
                and ref.mode in SUPPORTED_MODES
            )
        ]
        if refs:
            checkable_by_id[hit.memory_id] = refs
            for ref in refs:
                if ref.path not in seen_paths:
                    seen_paths.add(ref.path)
                    unique_paths.append(ref.path)

    if not unique_paths:
        return statuses

    try:
        checked = check_fn(unique_paths, timeout=timeout)
    except Exception:
        return statuses

    if not isinstance(checked, tuple) or len(checked) != 2:
        return statuses
    _, entries_by_path = checked
    if not isinstance(entries_by_path, Mapping):
        return statuses

    for memory_id, refs in checkable_by_id.items():
        ref_states: set[str] = set()
        for ref in refs:
            if ref.path not in entries_by_path:
                ref_states.add("unchecked")
                continue
            entry = entries_by_path[ref.path]
            if entry is None:
                ref_states.add("missing")
            elif (
                getattr(entry, "entry_type", None) == ref.entry_type
                and getattr(entry, "mode", None) in SUPPORTED_MODES
                and getattr(entry, "object_oid", None) == ref.object_oid
            ):
                ref_states.add("current")
            else:
                ref_states.add("stale")

        if "missing" in ref_states:
            statuses[memory_id] = "missing"
        elif "stale" in ref_states:
            statuses[memory_id] = "stale"
        elif "unchecked" in ref_states:
            statuses[memory_id] = "unchecked"
        elif "current" in ref_states:
            statuses[memory_id] = "current"

    return statuses
