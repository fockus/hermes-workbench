"""hermes-recall Task 10, stage 2: the BM25 cross-index merge strategies, measured on fixtures.

Integration level: real store files and FTS5 (the oracle for ``shared_df`` is FTS5's own ``bm25()`` on one
merged table); no embedder is involved."""

import json
import re
from pathlib import Path

import pytest
from rc_search_corpus import World

MERGE = Path(__file__).resolve().parents[2] / "recall" / "eval" / "merge"


@pytest.fixture
def world(recall_home):
    w = World(recall_home)
    yield w
    w.close()


def _crafted(world):
    """Two profile chunks, one wiki chunk among ten unrelated wiki pages."""
    world.doc("default", "p1.md", "restore restore restore restore")
    world.doc("default", "p2.md", "restore restore restore")
    world.doc("shared-wiki", "w1.md", "restore a b c", kind="wiki", scope="wiki:shared")
    for i in range(10):
        world.doc("shared-wiki", "f%d.md" % i, "x y z w", kind="wiki", scope="wiki:shared")
    return [(name, world(name)) for name in ("default", "shared-wiki")]


def _refs(pools, ranked):
    rows = {name: idx.chunks([cid for _, n, cid in ranked if n == name]) for name, idx in pools}
    return [rows[name][cid].ref for _, name, cid in ranked]


@pytest.mark.parametrize("strategy, order", [
    ("local_rank", ["w1.md", "p1.md", "p2.md"]),  # the profile's one-document N clamps its IDF to 1e-6
    ("per_index_norm", ["p1.md", "w1.md", "p2.md"]),  # both bests scale to 0; the profile's list comes first
    ("shared_df", ["p1.md", "p2.md", "w1.md"]),  # one N and DF: term frequency and length decide
])
def test_strategy_orders_three_chunk_case(world, strategy, order):
    from hermes_recall.eval_merge import STRATEGIES

    pools = _crafted(world)

    assert _refs(pools, STRATEGIES[strategy](pools, "restore", None)) == order


def test_shared_df_equals_fts5_bm25_on_one_merged_table(tmp_path):
    from hermes_recall.chunker import Chunk
    from hermes_recall.eval_merge import STRATEGIES, load
    from hermes_recall.search import _bm25
    from hermes_recall.store import Source, open_index

    checked = 0
    for path in sorted(MERGE.glob("*.jsonl")):
        pools, queries = load(path, tmp_path / path.stem)
        one = open_index(tmp_path / (path.stem + "-merged"), "one")
        try:
            for _, idx in pools:  # the same chunk bodies, all in one FTS5 table
                for kind, ref, scope, header, text in idx.rows(
                        "SELECT s.kind, s.ref, s.scope, c.header, c.text FROM chunks c JOIN sources s ON s.id = c.source_id"):
                    one.put_source(Source(kind, ref, scope, None, "test", ref, 0.0), [Chunk(0, "1-1", header, text)]).result()
            for query, _ in queries:
                ranked = STRATEGIES["shared_df"](pools, query, None)
                ours = {ref: key for ref, (key, _, _) in zip(_refs(pools, ranked), ranked)}
                theirs = {one.chunks([cid])[cid].ref: rank for cid, rank in _bm25(one, query, None)}
                assert ours.keys() == theirs.keys()
                assert all(ours[ref] == pytest.approx(theirs[ref], abs=1e-6) for ref in ours)
                checked += 1
        finally:
            one.close()
            for _, idx in pools:
                idx.close()
    assert checked >= 11  # restore + at least ten size-skewed queries


def test_merge_report_prints_every_strategy_and_names_the_mrr_winner(recall_home, capsys):
    from hermes_recall.eval import main

    assert main(["--merge", str(MERGE)]) == 0

    out = capsys.readouterr().out.splitlines()
    rows = {m.group(1): float(m.group(3)) for m in map(re.compile(r"^(\w+) top1=(\d\.\d+) mrr=(\d\.\d+)").match, out) if m}
    assert set(rows) == {"local_rank", "shared_df", "per_index_norm"}
    assert out[-1] == "winner=%s (by MRR)" % max(rows, key=rows.get)
    assert not (recall_home / "recall").exists()  # fixture indexes live in a temporary folder


def test_merge_fixtures_are_well_formed():
    lines = [json.loads(line) for path in MERGE.glob("*.jsonl") for line in path.read_text().splitlines()]
    queries = [row for row in lines if "query" in row]
    assert len(queries) >= 11 and all({"query", "answer"} == set(q) for q in queries)
    assert all(row["index"] in ("default", "shared-wiki") for row in lines if "query" not in row)


def test_merge_without_labelled_queries_exits_2_and_names_no_winner(tmp_path, capsys):
    from hermes_recall.eval import main

    assert main(["--merge", str(tmp_path / "no-such-folder")]) == 2

    captured = capsys.readouterr()
    assert "winner=" not in captured.out and "no labelled queries" in captured.err
