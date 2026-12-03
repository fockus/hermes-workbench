"""Hybrid search of hermes-recall (spec Task 5; REQ-009, REQ-010, REQ-011, REQ-012; design C3).

    search(indexes, *, profile, scope, query, k=8, all_scopes=False, embedder=None, reranker=None,
           source=None, since=None) -> Result

``indexes(name) -> Index`` is passed by the service (the profile's index and ``shared-wiki``); search
opens nothing itself. ``scope`` is the request's ``{kind, project_id}``: ``folder``/``project`` with a
project id search ``project:<id>``, anything else ``general``; ``wiki:shared`` is always added
(REQ-009). ``all_scopes=True`` searches every scope of the profile's index plus the shared wiki (REQ-010).

BM25 (FTS5) and dense cosine lists, each limited to the scope set, are fused by RRF (k=5); a hit's
``channels`` names every list that found it. Each channel is ranked once across both indexes (BM25 by
FTS5's ``bm25()`` with N, document frequencies and average length shared by both indexes, dense by
cosine), so the shared wiki's best chunk does not tie with the profile's best. Dense is skipped and ``degraded=True`` when there is no
embedder, an index's ``model_id()`` differs from the embedder's, or an index with chunks has no vectors;
``degraded=True`` also when hits were found and none of them came from dense (the scope is not embedded yet).
Wiki hits are expanded by one hop of wiki links (``search_graph``). ``reranker(query, fragments)``
reorders the top 30 fused hits by its scores (REQ-012); scores stay the RRF scores (plus the recency bonus).

Query-time only, nothing is indexed differently: exact-duplicate chunk texts are collapsed, keeping the
copy of the higher-priority source (memory_bank over wiki over sessions, then the newer chunk); every
fused score gets an additive recency bonus from the chunk's own date (half-life 14 days); ``source``
keeps chunks of one ``sources.kind`` (``SOURCES``) and ``since`` (an ISO ``YYYY-MM-DD`` date) those dated
on or after it, both refused with ValueError when malformed.
"""

from __future__ import annotations

import logging
import math
import re
import time
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date
from typing import Callable, Sequence

import numpy as np

from hermes_recall.search_graph import Candidate, expand

log = logging.getLogger(__name__)
RRF_K = 5  # measured: 60 lets a passage both channels rank twentieth pass one that meaning alone ranks first
MAX_K = 20
RERANK_TOP = 30
CANDIDATES = 50  # length of each channel's list before fusion
POOL_CUT = 4 * CANDIDATES  # matches of one index, best by its own BM25, rescored with the shared statistics
SHARED_WIKI = "shared-wiki"
SHARED_SCOPE = "wiki:shared"
_WORD = re.compile(r"\w+")
_TERM = re.compile(r"[^\W_]+")  # unicode61 tokens: letters and digits; "_" separates
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
K1, B = 1.2, 0.75  # FTS5 bm25() defaults
SOURCES = ("session", "memory_bank", "wiki")  # values of the source filter (a chunk's ``sources.kind``)
SOURCE_PRIORITY = {"memory_bank": 0, "wiki": 1}  # exact-duplicate preference; sessions and summaries come last
RECENCY_HALF_LIFE_DAYS = 14.0  # a chunk's recency bonus halves every two weeks
RECENCY_WEIGHT = 0.5 / (RRF_K + 1)  # at age zero half a rank-1 channel vote: it breaks ties, not relevance

Reranker = Callable[[str, list[str]], Sequence[float]]


@dataclass(frozen=True)
class Hit:
    source: str  # "session", "session_summary", "compaction", "memory_bank", "wiki", ...
    ref: str
    lines: tuple[int, int] | None
    scope: str
    fragment: str
    score: float
    channels: tuple[str, ...]  # ("bm25", "dense", "graph")


@dataclass(frozen=True)
class Result:
    hits: list[Hit]
    model: str | None
    degraded: bool


def scope_set(scope: dict, all_scopes: bool) -> set[str] | None:
    """The scopes a search may return; ``None`` means every scope of the profile's index."""
    if all_scopes:
        return None
    project = scope.get("project_id") if scope.get("kind") in ("folder", "project") else None
    return {"project:%s" % project if project else "general", SHARED_SCOPE}


def parse_since(value: str) -> str:
    """``value`` as a ``YYYY-MM-DD`` date string; ValueError unless it is exactly that (the request
    boundary validates with this, so a bad filter fails before any index is read)."""
    if not isinstance(value, str) or not _ISO_DATE.fullmatch(value):
        raise ValueError("since must be an ISO date (YYYY-MM-DD), not %r" % (value,))
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise ValueError("since is not a date: %r" % (value,)) from None


def _day(header: str) -> str | None:
    """The chunk's own date as ``YYYY-MM-DD``: ``chunker.header`` writes ``[kind · ref · date · scope]``, so the
    last two fields are the date and the scope and a date inside the ref never wins. None without one."""
    try:
        return date.fromisoformat(header.rsplit(" · ", 2)[-2]).isoformat()
    except (ValueError, IndexError):
        return None


def _allows(row, source: str | None, since: str | None) -> bool:
    """Whether a chunk row passes the source and since filters; an undated chunk never passes ``since``."""
    if source is not None and row.kind != source:
        return False
    return since is None or (_day(row.header) or "") >= since


def _recency(header: str) -> float:
    """``0.5 ** (age_days / 14)`` in (0, 1] from the chunk's own date; 1.0 when it has none (no age, no penalty)."""
    day = _day(header)
    if day is None:
        return 1.0
    age_days = max(0.0, (time.time() - time.mktime(date.fromisoformat(day).timetuple())) / 86400.0)
    return 0.5 ** (age_days / RECENCY_HALF_LIFE_DAYS)


def _keep_key(cand: Candidate) -> tuple:
    """Larger is better: source priority, then the newer chunk, then the higher fused score."""
    return -SOURCE_PRIORITY.get(cand.row.kind, len(SOURCE_PRIORITY)), _day(cand.row.header) or "", cand.score


def _dedup(cands: list[Candidate]) -> list[Candidate]:
    """One candidate per exact chunk text, preferring the copy ``_keep_key`` ranks higher, at the position where
    the text first ranked: the fused (and reranker) order stays, only the repeated copy goes."""
    at: dict[str, int] = {}
    out: list[Candidate] = []
    for cand in cands:
        seen = at.get(cand.row.text)
        if seen is None:
            at[cand.row.text] = len(out)
            out.append(cand)
        elif _keep_key(cand) > _keep_key(out[seen]):
            out[seen] = cand
    return out


def search(indexes: Callable, *, profile: str, scope: dict, query: str, k: int = 8, all_scopes: bool = False,
           embedder=None, reranker: Reranker | None = None, source: str | None = None,
           since: str | None = None) -> Result:
    if source is not None and source not in SOURCES:
        raise ValueError("source must be one of %s, not %r" % (", ".join(SOURCES), source))
    if since is not None:
        since = parse_since(since)
    k = max(0, min(int(k), MAX_K))
    model = getattr(embedder, "model_id", None)
    pools = [(name, indexes(name)) for name in dict.fromkeys((profile, SHARED_WIKI))]
    ready = {name: _dense_ready(idx, model) for name, idx in pools}
    degraded = model is None or False in ready.values()
    if k == 0:
        return Result([], model, degraded)
    allowed = scope_set(scope, all_scopes)
    qvec = None
    if model is not None and True in ready.values():
        qvec = np.asarray(embedder.embed_query(query), dtype=np.float32)
    filters = {"source": source, "since": since}
    ranked = _dedup(_fuse(pools, ready, model, query, qvec, allowed, compactions=False, **filters))
    if reranker is not None and ranked:
        top = ranked[:RERANK_TOP]
        try:
            scores = list(reranker(query, [c.row.text for c in top]))
            ranked = [top[i] for i in sorted(range(len(top)), key=lambda i: -scores[i])] + ranked[RERANK_TOP:]
        except Exception:  # noqa: BLE001 - the fused order is an answer too
            log.exception("recall: the reranker failed")
    if len(ranked) < k:  # a compaction summary repeats turns that are indexed themselves: it only fills free places
        ranked += _fuse(pools, ready, model, query, qvec, allowed, compactions=True, **filters)
    if not any("dense" in c.channels for c in ranked):
        degraded = True  # only BM25 answered for this scope set
    ranked = _dedup(ranked)[:k]  # a duplicate must not take a top-k slot from a unique chunk
    seen = {c.row.text for c in ranked}
    for cand in expand(dict(pools), ranked, allowed):
        if cand.row.text not in seen and _allows(cand.row, source, since):
            seen.add(cand.row.text)
            ranked.append(cand)
    return Result([_hit(c) for c in ranked], model, degraded)


def _fuse(pools, ready: dict, model: str | None, query: str, qvec, allowed: set[str] | None,
          **filters) -> list[Candidate]:
    """The candidates of both channels under ``filters`` (``_filter_sql``), best fused score first."""
    lists: dict[str, list[tuple[float, str, int]]] = {"bm25": bm25_shared(pools, query, allowed, **filters), "dense": []}
    rows: dict[str, dict] = {}
    for name, idx in pools:
        ids = {cid for _, owner, cid in lists["bm25"] if owner == name}
        if qvec is not None and ready[name]:
            dense = _dense(idx, model, qvec, allowed, **filters)
            lists["dense"] += [(key, name, cid) for cid, key in dense]
            ids.update(cid for cid, _ in dense)
        rows[name] = idx.chunks(ids)
    fused: dict[tuple[str, int], Candidate] = {}
    for channel, entries in lists.items():  # one RRF rank per channel across both indexes (lower key is better)
        for rank, (_, name, cid) in enumerate(sorted(entries, key=lambda e: e[0])[:CANDIDATES], start=1):
            # the indexer may have replaced or rescoped the chunk since the channel query
            if cid not in rows[name] or (allowed is not None and rows[name][cid].scope not in allowed):
                continue
            if not _allows(rows[name][cid], filters["source"], filters["since"]):
                continue
            cand = fused.setdefault((name, cid), Candidate(name, rows[name][cid]))
            cand.score += 1.0 / (RRF_K + rank)
            cand.channels.append(channel)
    # Additive, not multiplicative: a bonus lifts fresh chunks without shrinking the score of an old but relevant
    # one, so recall of older memory keeps its rank and only near-ties go to the newer chunk.
    for cand in fused.values():
        cand.score += RECENCY_WEIGHT * _recency(cand.row.header)
    return sorted(fused.values(), key=lambda c: -c.score)


def _dense_ready(idx, model: str | None) -> bool | None:
    """Whether dense can answer for ``idx`` (same model, vectors present); None for an index without chunks."""
    if not idx.rows("SELECT 1 FROM chunks LIMIT 1"):
        return None
    if model is None:
        return False
    return idx.model_id() == model and bool(idx.rows("SELECT 1 FROM vectors WHERE model_id = ? LIMIT 1", (model,)))


def _filter_sql(allowed: set[str] | None, source: str | None = None, since: str | None = None,
                compactions: bool | None = None) -> tuple[str, list[str]]:
    """The SQL of the scope set and of the source and since filters over ``chunks c JOIN sources s``. They cut
    inside each channel's query: filtering a finished top list would lose every match ranked below it."""
    where, args = " AND s.kind != 'description'", []
    if allowed is not None:
        where += " AND s.scope IN (%s)" % ",".join("?" * len(allowed))
        args += sorted(allowed)
    if source is not None:
        where += " AND s.kind = ?"
        args.append(source)
    if since is not None:  # the chunk's own date: the ten characters before " · scope]" (chunker.header)
        where += " AND substr(c.header, length(c.header) - length(s.scope) - 13, 10) >= ?"
        args.append(since)
    if compactions is not None:
        where += " AND s.kind %s 'compaction'" % ("=" if compactions else "!=")
    return where, args


def _match(query: str) -> str:
    """The FTS5 expression of ``query``: each ``\\w+`` word a quoted phrase (``foo_bar`` is the phrase ``foo bar``), ORed."""
    return " OR ".join('"%s"' % w for w in _WORD.findall(query))


def _bm25(idx, query: str, allowed: set[str] | None, source: str | None = None) -> list[tuple[int, float]]:
    """``(chunk id, FTS5 rank)`` in BM25 order (lower rank is better), scope-filtered inside the query (``Index.fts`` has no scope filter, and
    cutting its list before filtering would let other scopes crowd the current one out)."""
    if not _WORD.search(query):
        return []
    where, args = _filter_sql(allowed, source)
    return [(cid, rank) for cid, rank in idx.rows(
        "SELECT f.rowid, f.rank FROM chunks_fts f JOIN chunks c ON c.id = f.rowid JOIN sources s ON s.id = c.source_id "
        "WHERE chunks_fts MATCH ?" + where + " ORDER BY f.rank LIMIT ?", [_match(query), *args, CANDIDATES])]


def _fold(term: str) -> str:
    """unicode61 ``remove_diacritics=1``: Latin letters lose their diacritics, other scripts keep them (ё, й)."""
    if term.isascii():
        return term
    return "".join(unicodedata.normalize("NFD", c)[0] if "\u00c0" <= c <= "\u024f" or "\u1e00" <= c <= "\u1eff"
                   else c for c in term)


def terms(text: str) -> list[str]:
    """Tokens of ``text`` as FTS5's unicode61 tokenizer makes them."""
    return [_fold(t) for t in _TERM.findall(text.lower())]


def _varint(blob: bytes, pos: int) -> tuple[int, int]:
    """One SQLite varint (FTS5's on-disk integers) at ``pos``: ``(value, next position)``."""
    value = 0
    for i in range(8):
        byte = blob[pos + i]
        value = (value << 7) | (byte & 0x7F)
        if byte < 0x80:
            return value, pos + i + 1
    return (value << 8) | blob[pos + 8], pos + 9


def _totals(idx, phrases: list[tuple[str, ...]]) -> tuple[int, int, list[int]]:
    """``(rows, tokens, document frequency per phrase)`` of ``chunks_fts``; rows and tokens from FTS5's averages
    record (``chunks_fts_data`` id 1). One statement, one snapshot: an indexer commit between separate reads
    could give a df above N, and the idf's log would raise."""
    counts = "".join(", (SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH ?)" for _ in phrases)
    block, *df = idx.rows("SELECT (SELECT block FROM chunks_fts_data WHERE id = 1)" + counts,
                          ['"%s"' % " ".join(p) for p in phrases])[0]
    if not block:
        return 0, 0, df
    rows, pos = _varint(block, 0)
    return rows, _varint(block, pos)[0], df


def _phrases(query: str) -> list[tuple[str, ...]]:
    """The phrases of ``_match(query)`` as unicode61 token tuples, in query order (FTS5 scores repeats again)."""
    return [p for p in (tuple(terms(w)) for w in _WORD.findall(query)) if p]


def _hits(tokens: list[str], phrase: tuple[str, ...]) -> int:
    """Occurrences of ``phrase`` in ``tokens`` (FTS5 phrase instances, overlaps included)."""
    n = len(phrase)
    return sum(1 for i in range(len(tokens) - n + 1) if tuple(tokens[i:i + n]) == phrase)


def bm25_shared(pools, query: str, allowed: set[str] | None, **filters) -> list[tuple[float, str, int]]:
    """The best ``CANDIDATES`` ``(key, index name, chunk id)``, best first: FTS5's ``bm25()`` as one table over
    every pool would give it (N, document frequency per phrase and average length summed over the pools).
    Each pool gives its best ``POOL_CUT`` matches by its own BM25, far more than the cut: an index's own top list
    is ordered by its own statistics, and a short one can miss the shared best. Ranks of separate indexes are not comparable: a sparse
    wiki's own document frequency would let a weak wiki chunk outrank a strong profile chunk (eval_merge)."""
    phrases = _phrases(query)
    if not phrases:
        return []
    where, args = _filter_sql(allowed, **filters)
    found = [(name, idx.rows(
        "SELECT f.rowid, f.body, d.sz FROM chunks_fts f JOIN chunks_fts_docsize d ON d.id = f.rowid "
        "JOIN chunks c ON c.id = f.rowid JOIN sources s ON s.id = c.source_id WHERE chunks_fts MATCH ?" + where
        + " ORDER BY f.rank LIMIT ?", [_match(query), *args, POOL_CUT])) for name, idx in pools]
    if not any(rows for _, rows in found):
        return []
    n = tokens = 0
    df: Counter = Counter()
    unique = sorted(set(phrases))  # fts5vocab needs a TEMP table, which the query_only reader refuses
    for _, idx in pools:
        rows, size, counts = _totals(idx, unique)
        n, tokens = n + rows, tokens + size
        df.update(dict(zip(unique, counts)))
    avgdl = tokens / n if n else 1.0
    idf = {p: max(math.log((n - df[p] + 0.5) / (df[p] + 0.5)), 1e-6) for p in df}  # FTS5 floors idf at 1e-6
    out = []
    for name, rows in found:
        for cid, body, size in rows:
            body_terms = terms(body)
            tf = {p: _hits(body_terms, p) for p in set(phrases)}
            norm = K1 * (1 - B + B * _varint(size, 0)[0] / avgdl)
            out.append((-sum(idf[p] * tf[p] * (K1 + 1) / (tf[p] + norm) for p in phrases if tf[p]), name, cid))
    return sorted(out, key=lambda e: e[0])[:CANDIDATES]


def _dense(idx, model: str, qvec: np.ndarray, allowed: set[str] | None, **filters) -> list[tuple[int, float]]:
    """``(chunk id, -cosine)``, best first."""
    # ponytail: brute-force cosine over all chunks of the scope; switch to an ANN index (hnswlib or sqlite-vec) when a scope passes ~200k chunks.
    ids, mat = idx.vectors(model)
    if not ids or mat.shape[1] != qvec.shape[0]:
        return []
    ids = np.asarray(ids)
    where, args = _filter_sql(allowed, **filters)
    inside = {cid for (cid,) in idx.rows(
        "SELECT c.id FROM chunks c JOIN sources s ON s.id = c.source_id WHERE 1 = 1" + where, args)}
    keep = np.fromiter((cid in inside for cid in ids), dtype=bool, count=len(ids))
    ids, mat = ids[keep], mat[keep]
    if not len(ids):
        return []
    norms = np.linalg.norm(mat, axis=1)
    mat, qvec = mat / np.where(norms == 0, 1.0, norms)[:, None], qvec / (np.linalg.norm(qvec) or 1.0)
    cosine = mat @ qvec
    _described(idx, model, qvec, ids, mat, cosine)
    return [(int(ids[i]), -float(cosine[i])) for i in np.argsort(-cosine, kind="stable")[:CANDIDATES]]


def _described(idx, model: str, qvec: np.ndarray, ids: np.ndarray, mat: np.ndarray, cosine: np.ndarray) -> None:
    """Raise ``cosine`` of the passages that the best matching descriptions lead to: a description speaks the
    question's language where its source may not, and it votes with its own score for the passage of that source
    closest to it. Only passages already in ``ids`` (inside the search's filters) gain."""
    notes = idx.rows("SELECT s.ref, v.blob FROM vectors v JOIN chunks c ON c.id = v.chunk_id "
                     "JOIN sources s ON s.id = c.source_id WHERE s.kind = 'description' AND v.model_id = ?", (model,))
    if not notes:
        return
    vectors = np.stack([np.frombuffer(blob, dtype=np.float32) for _, blob in notes])
    vectors = vectors / np.maximum(np.linalg.norm(vectors, axis=1), 1e-9)[:, None]
    votes = vectors @ qvec
    at = {int(cid): row for row, cid in enumerate(ids)}
    passages: dict[str, list[int]] = {}
    for cid, ref in idx.rows("SELECT c.id, s.ref FROM chunks c JOIN sources s ON s.id = c.source_id "
                             "WHERE s.kind != 'description'"):
        if cid in at:
            passages.setdefault(ref, []).append(at[cid])
    reachable = [i for i in np.argsort(-votes, kind="stable") if notes[i][0] in passages][:CANDIDATES]
    for i in reachable:
        rows = passages[notes[i][0]]
        best = rows[int(np.argmax(mat[rows] @ vectors[i]))]
        cosine[best] = max(cosine[best], votes[i])


def _hit(cand: Candidate) -> Hit:
    row = cand.row
    lines = tuple(int(x) for x in row.lines.split("-")) if row.lines else None
    return Hit(source=row.kind, ref=row.ref, lines=lines, scope=row.scope, fragment=row.text,
               score=cand.score, channels=tuple(cand.channels))
