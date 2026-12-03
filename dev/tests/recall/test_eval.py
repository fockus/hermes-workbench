"""hermes-recall Task 10: the evaluation harness (REQ-017) and the drift calibration (REQ-007, design C5).

Integration level: a tiny bank and a stock ``state.db`` in a temporary HERMES_HOME, real store files in the
harness's temporary index; only the embedder and the clock are fakes (injected, no monkeypatch)."""

import json
import re

import pytest
from rc_search_corpus import FakeEmbedder
from rc_world import add_session, msg, write

E = [tuple(1.0 if i == j else 0.0 for i in range(5)) for j in range(5)]
FIXED = {"kestrel": E[2], "marmot": E[3], "stoat": E[4], "plover": E[0], "badger": E[1]}
LINE = re.compile(r"^(\S+) top5=(\d\.\d\d) p95_ms=(\d+\.\d) peak_mb=(\d+)$")


def _bank(home):
    for name in ("kestrel", "marmot", "badger"):
        write(home / ".memory-bank" / ("%s.md" % name), "# %s\n\nfield note on the %s\n" % (name, name))
    for n in range(5):  # five documents closer to "plover" than its labelled source badger.md
        write(home / ".memory-bank" / ("plover-%d.md" % n), "# plover %d\n\nplover sighting\n" % n)
    add_session(home, "sess-42", [msg("user", "where did the stoat den go"), msg("assistant", "under the stoat log")])


def _questions(home, rows):
    return write(home / "questions.jsonl", "".join(json.dumps(r) + "\n" for r in rows))


KNOWN = [{"question": "kestrel", "source": "kestrel.md"}, {"question": "marmot", "source": "marmot.md"},
         {"question": "stoat", "source": "sess-42"}, {"question": "plover", "source": "badger.md"}]


def _loader(name):
    if name == "nope":
        raise ValueError("unknown embedding model 'nope'")
    return FakeEmbedder(FIXED, model_id="fake/%s" % name)


def _run(argv, **kw):
    from hermes_recall.eval import main

    return main(argv, loader=kw.pop("loader", _loader), **kw)


def test_eval_three_of_four_known_answers_prints_rate_075(recall_home, capsys):
    _bank(recall_home)

    code = _run(["--questions", str(_questions(recall_home, KNOWN)), "--models", "frida"])

    lines = capsys.readouterr().out.splitlines()
    assert code == 0
    assert len(lines) == 1 and LINE.match(lines[0]).group(1, 2) == ("frida", "0.75")


def test_eval_p95_of_twenty_injected_latencies_is_nearest_rank(recall_home, capsys):
    _bank(recall_home)
    latencies = [7, 3, 20, 1, 15, 9, 2, 18, 4, 11, 6, 13, 19, 5, 8, 17, 10, 12, 14, 16]  # ms, 1..20 shuffled
    ticks = iter([t for i, ms in enumerate(latencies) for t in (i * 1.0, i * 1.0 + ms / 1000.0)])

    _run(["--questions", str(_questions(recall_home, KNOWN * 5)), "--models", "pplx-v1"], clock=lambda: next(ticks))

    assert LINE.match(capsys.readouterr().out.strip()).group(3) == "19.0"


def test_eval_report_has_one_line_per_model_and_unavailable_reason(recall_home, capsys):
    _bank(recall_home)

    code = _run(["--questions", str(_questions(recall_home, KNOWN)), "--models", "frida,nope,pplx-context"])

    lines = capsys.readouterr().out.splitlines()
    assert code == 0 and len(lines) == 3
    assert [LINE.match(lines[i]).group(1) for i in (0, 2)] == ["frida", "pplx-context"]
    assert lines[1] == "nope unavailable: unknown embedding model 'nope'"


def test_eval_writes_eval_json_and_never_opens_the_live_index(recall_home, capsys):
    _bank(recall_home)
    write(recall_home / "recall" / "eval.json", json.dumps({"pplx-v1": {"top5": 0.5, "p95_ms": 1.0, "peak_mb": 9}}))

    _run(["--questions", str(_questions(recall_home, KNOWN)), "--models", "frida,nope"])

    saved = json.loads((recall_home / "recall" / "eval.json").read_text())
    assert set(saved) == {"frida", "pplx-v1"}  # earlier models kept, the unavailable one not recorded
    assert set(saved["frida"]) == {"top5", "p95_ms", "peak_mb"} and saved["frida"]["top5"] == 0.75
    assert sorted(p.name for p in (recall_home / "recall").iterdir()) == ["eval.json"]


@pytest.mark.parametrize("bad", [{"question": "x"}, {"question": "x", "source": ""}, {"question": " ", "source": "a.md"}])
def test_eval_bad_question_line_exits_2_with_its_line_number(recall_home, capsys, bad):
    path = write(recall_home / "q.jsonl", json.dumps(KNOWN[0]) + "\n" + json.dumps(bad) + "\n")

    with pytest.raises(SystemExit) as exc:
        _run(["--questions", str(path), "--models", "frida"])

    assert exc.value.code == 2
    assert "q.jsonl:2:" in capsys.readouterr().err


@pytest.mark.parametrize("break_corpus", ["projects_db", "document"])
def test_eval_unreadable_corpus_fails_and_keeps_eval_json(recall_home, capsys, break_corpus):
    _bank(recall_home)
    before = json.dumps({"frida": {"top5": 0.5, "p95_ms": 1.0, "peak_mb": 9}})
    write(recall_home / "recall" / "eval.json", before)
    if break_corpus == "projects_db":
        write(recall_home / "projects.db", "not a database")
    else:
        (recall_home / ".memory-bank" / "kestrel.md").chmod(0)

    code = _run(["--questions", str(_questions(recall_home, KNOWN)), "--models", "frida"])

    assert code == 1 and capsys.readouterr().out == ""
    assert (recall_home / "recall" / "eval.json").read_text() == before


def test_evaluate_reads_refs_without_one_sql_variable_per_chunk(recall_home):
    import sqlite3

    from hermes_recall.eval import build_corpus, embed_corpus, evaluate
    from hermes_recall.store import open_index

    _bank(recall_home)
    idx = open_index(recall_home / "scratch", "eval")
    try:
        build_corpus(recall_home, "default", idx)
        embedder = FakeEmbedder(FIXED, model_id="fake/x")
        embed_corpus(idx, embedder)
        idx._reader.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 2)  # far fewer than the corpus's chunks

        rate, _ = evaluate(idx, embedder, KNOWN, clock=lambda: 0.0)
    finally:
        idx.close()

    assert rate == 0.75


# --- drift calibration (REQ-007, design C5) ---------------------------------------------------------

DRIFT = {"zed": (1.0, 0.0)}
WORDS = " one two three four five six seven"  # seven filler words: every message has eight


def _pair(word, cos, shift):
    sin = (1.0 - cos * cos) ** 0.5
    DRIFT[word] = (cos, sin)
    return {"history": ["zed"] * 6, "message": word + WORDS, "shift": shift}


def test_calibrate_picks_f1_maximising_threshold_skips_short_and_writes_drift_json(recall_home, capsys):
    rows = [_pair(w, c, s) for w, c, s in [("aaa", 1.0, False), ("bbb", 0.8, False), ("ccc", 0.6, True),
                                           ("ddd", 0.4, False), ("eee", 0.2, True), ("fff", 0.0, True)]]
    rows.append({"history": ["zed"], "message": "too short to count here", "shift": True})
    pairs = write(recall_home / "pairs.jsonl", "".join(json.dumps(r) + "\n" for r in rows))

    _run(["--calibrate", str(pairs), "--model", "frida"], loader=lambda name: FakeEmbedder(DRIFT, model_id="m/x"))

    # t=0.7 shifts {0.0, 0.2, 0.4, 0.6}: tp 3, fp 1, fn 0 -> F1 6/7, the best of the five midpoints
    assert capsys.readouterr().out.strip() == "drift threshold=0.700 f1=0.857 pairs=6 skipped=1"
    saved = json.loads((recall_home / "recall" / "drift.json").read_text())
    assert saved["model_id"] == "m/x" and (saved["pairs"], saved["skipped"]) == (6, 1)
    assert saved["threshold"] == pytest.approx(0.7) and saved["f1"] == pytest.approx(6 / 7)


def test_best_threshold_tie_goes_to_the_smaller_threshold():
    from hermes_recall.eval_calibrate import best_threshold

    # after 1 item: tp 1, fn 1 -> 2/3; after 4 items: tp 2, fp 2 -> 2/3 as well
    t, f1 = best_threshold([0.1, 0.3, 0.5, 0.7, 0.9], [True, False, False, True, False])

    assert (t, f1) == (pytest.approx(0.2), pytest.approx(2 / 3))


def test_example_inputs_parse_as_questions_and_pairs():
    from pathlib import Path

    from hermes_recall.eval import _is_question
    from hermes_recall.eval_calibrate import _is_pair, read_jsonl

    folder = Path(__file__).resolve().parents[2] / "recall" / "eval"

    assert len(read_jsonl(folder / "questions.example.jsonl", _is_question, "question")) == 30
    assert all(len(p["history"]) <= 5 for p in read_jsonl(folder / "drift.example.jsonl", _is_pair, "pair"))
