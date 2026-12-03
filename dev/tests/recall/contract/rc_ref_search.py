"""Reference hybrid search (never the product): BM25 + dense fused by RRF (k=60), scope filter, one
wiki-link hop, optional reranker over the top 20. ``engine.V`` holds the REQ ids to violate."""

from __future__ import annotations

import time

import rc_ref_sources as src
from rc_ref_engine import STALE, WORD

RRF_K = 60


def _allowed(engine, scope: dict, all_scopes: bool) -> set | None:
    if "REQ-009" in engine.V or (all_scopes and "REQ-010" not in engine.V):
        return None
    return {src.scope_of(scope.get("project_id") if scope.get("kind") in ("project", "folder") else None), "wiki:shared"}


def _dense_ok(engine, names: list[str]) -> bool:
    model = getattr(engine.embedder, "model_id", None)
    return (model is not None and not engine.rebuilding
            and all(engine.index(n).meta("model_id") in (None, model) for n in names))


def _hit(name: str, cid: int, row: tuple, score: float, channels: list) -> dict:
    kind, ref, lines, scope, text = row
    span = [int(x) for x in lines.split("-")] if lines else None
    return {"source": kind, "ref": ref, "lines": span, "scope": scope, "fragment": text[:400], "score": score,
            "channels": channels, "_key": (name, cid), "_text": text}


def _hop(engine, hits: list[dict]) -> list[dict]:
    keys = {h["_key"]: h for h in hits}
    extra = []
    for hit in [h for h in hits if h["source"] == "wiki"]:
        name = hit["_key"][0]
        idx = engine.index(name)
        for target in src.links(hit["_text"]):
            rows = idx.rows("SELECT c.id FROM chunks c JOIN sources s ON s.id = c.source_id WHERE s.kind = 'wiki' "
                            "AND (s.ref = ? OR s.ref LIKE ?) ORDER BY c.ordinal LIMIT 1", (target, "%/" + target))
            for (cid,) in rows:
                if (name, cid) in keys:
                    keys[(name, cid)]["channels"].append("graph")
                else:
                    row = idx.chunk_rows([cid])[cid]
                    keys[(name, cid)] = _hit(name, cid, row, hit["score"] / 2, ["graph"])
                    extra.append(keys[(name, cid)])
    return extra


def search(engine, body: dict) -> dict:
    engine.idle_check()
    if time.time() - engine.last_reconcile > STALE:
        engine.reconcile()
    profile, query = body["profile"], str(body.get("query") or "")
    if body.get("embed_only"):
        engine._use()
        return {"hits": [], "embedding": list(engine.embedder.embed_query(query)), "model": engine.embedder.model_id,
                "degraded": False}
    k = int(body.get("k") or 10)
    allowed = _allowed(engine, body.get("scope") or {}, bool(body.get("all_scopes")))
    names = [profile, "shared-wiki"]
    dense = _dense_ok(engine, names)
    qvec = None
    if dense:
        engine._use()
        qvec = engine.embedder.embed_query(query)
    fused: dict = {}
    for name in names:
        idx = engine.index(name)
        lists = {"bm25": idx.bm25(WORD.findall(query.lower()))}
        if dense:
            lists["dense"] = idx.dense(engine.embedder.model_id, qvec)
        rows = idx.chunk_rows({c for ids in lists.values() for c in ids})
        for channel, ids in lists.items():
            ids = [c for c in ids if c in rows and (allowed is None or rows[c][3] in allowed)]
            for rank, cid in enumerate(ids):
                hit = fused.setdefault((name, cid), _hit(name, cid, rows[cid], 0.0, []))
                hit["score"] += 1.0 / (RRF_K + rank + 1)
                hit["channels"].append(channel)
    hits = sorted(fused.values(), key=lambda h: -h["score"])
    if engine.reranker is not None and "REQ-012" not in engine.V and hits:
        top = hits[:20]
        scores = engine.reranker(query, [h["_text"] for h in top])
        hits = [h for _, h in sorted(zip(scores, top), key=lambda p: -p[0])] + hits[20:]
    hits = hits[:k]
    if "REQ-011" not in engine.V:
        hits += _hop(engine, hits)
    for h in hits:
        h.pop("_key"), h.pop("_text")
    return {"hits": hits, "model": getattr(engine.embedder, "model_id", None), "degraded": not dense}

