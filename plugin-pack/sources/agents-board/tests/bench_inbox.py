"""inbox-delivery bench: board at 2000 entries, inbox with pending lines.

Four paths are measured around the public callback only:

* ``quiet``  — the first call of a turn with no pending bytes (one stat of the inbox plus the two
  bounded offset reads; the inbox file itself is never opened);
* ``llm_request_quiet`` — a turn already staged its batch and a later provider request finds no new
  bytes (a stat plus the two offset reads, no scan, no inbox open);
* ``inject`` — the first call of a turn with five new messages (the full read + frame + position
  advance);
* ``llm_request_inject`` — five messages arrive after the turn's first injection; the core's
  per-model-call ``llm_request`` middleware reads only the extension and appends it to the request.

Run from the plugin dir:
    TMPDIR="$TMPDIR" python3 tests/bench_inbox.py --samples 200 --runs 3

Prints one JSON document with p50/p95/max milliseconds per path.
"""

import argparse
import json
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import support  # noqa: E402

BOARD_SIZE = 2000
PENDING = 50
INJECT_BATCH = 5


def percentile(values, fraction):
    ordered = sorted(values)
    index = min(max(int(round(fraction * len(ordered))) - 1, 0), len(ordered) - 1)
    return ordered[index]


def seed(board, size):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()
    board.path.parent.mkdir(parents=True, exist_ok=True)
    board.path.write_text(json.dumps({
        "version": 1, "updated_at": "",
        "agents": {"seed-%04d" % i: {"agent_id": "seed-%04d" % i, "kind": "subagent",
                                    "status": "completed", "session_id": "seed-%04d" % i,
                                    "created_at": base, "updated_at": base, "stopped_at": base}
                   for i in range(size)}}, ensure_ascii=False), "utf-8")


def run(plugin, samples):
    board = plugin.registry.Board(Path(tempfile.mkdtemp()) / "agents")
    try:
        seed(board, BOARD_SIZE)
        hooks = plugin.Hooks(support.FakeCtx(), board)
        for i in range(PENDING):
            hooks.inbox.append("sess-b", "sess-a", "pending %d" % i)
        for turn in range(10):
            tid = "drain-%d" % turn
            out = hooks.pre_llm_call(session_id="sess-b", user_message="hi", turn_id=tid)
            support.provider_receipt(hooks, tid, out["context"])
        quiet = []
        for turn in range(samples):
            started = time.perf_counter()
            hooks.pre_llm_call(session_id="sess-b", user_message="hi", turn_id="quiet-%d" % turn)
            quiet.append((time.perf_counter() - started) * 1000)
        inject = []
        for i in range(samples):
            for j in range(INJECT_BATCH):
                hooks.inbox.append("sess-b", "sess-a", "msg %d/%d" % (i, j))
            started = time.perf_counter()
            out = hooks.pre_llm_call(session_id="sess-b", user_message="hi", turn_id="inject-%d" % i)
            inject.append((time.perf_counter() - started) * 1000)
            if out is None:
                raise AssertionError("inject path delivered nothing")
            support.provider_receipt(hooks, "inject-%d" % i, out["context"])
        llm_quiet = []
        for i in range(samples):
            tid = "llmquiet-%d" % i
            hooks.inbox.append("sess-b", "sess-a", "lq %d" % i)
            staged = hooks.pre_llm_call(session_id="sess-b", user_message="hi", turn_id=tid)
            if staged is None:
                raise AssertionError("llm_request quiet setup delivered nothing")
            for _ in range(3):  # later provider requests of the same turn: stat + offset reads, no scan
                started = time.perf_counter()
                out = hooks.llm_request(request={"messages": [{"role": "user", "content": staged["context"]}]},
                                        session_id="sess-b", turn_id=tid)
                llm_quiet.append((time.perf_counter() - started) * 1000)
                if out is not None:
                    raise AssertionError("the quiet path injected something")
            support.provider_receipt(hooks, tid, staged["context"])
        midturn = []
        for i in range(samples):
            tid = "midturn-%d" % i
            hooks.inbox.append("sess-b", "sess-a", "mt %d/0" % i)
            staged = hooks.pre_llm_call(session_id="sess-b", user_message="hi", turn_id=tid)
            if staged is None:
                raise AssertionError("mid-turn setup delivered nothing")
            hooks.pre_api_request(turn_id=tid, api_request_id=tid + ":api:1",
                                  request_messages=[{"role": "user", "content": staged["context"]}])
            hooks.post_api_request(turn_id=tid, api_request_id=tid + ":api:1")
            for j in range(1, INJECT_BATCH):
                hooks.inbox.append("sess-b", "sess-a", "mt %d/%d" % (i, j))
            started = time.perf_counter()
            out = hooks.llm_request(request={"messages": [{"role": "user", "content": staged["context"]}]},
                                    session_id="sess-b", turn_id=tid)
            midturn.append((time.perf_counter() - started) * 1000)
            if out is None:
                raise AssertionError("the per-call middleware delivered nothing")
            hooks.pre_api_request(turn_id=tid, api_request_id=tid + ":api:2",
                                  request_messages=out["request"]["messages"])
            hooks.post_api_request(turn_id=tid, api_request_id=tid + ":api:2")
            hooks.post_llm_call(turn_id=tid)
        return quiet, inject, llm_quiet, midturn
    finally:
        import shutil
        shutil.rmtree(str(board.root.parent), ignore_errors=True)


def bench(samples=200, runs=3):
    plugin = support.load()
    quiet, inject, llm_quiet, llm_inject = [], [], [], []
    for _ in range(runs):
        q, i, lq, li = run(plugin, samples)
        quiet.extend(q)
        inject.extend(i)
        llm_quiet.extend(lq)
        llm_inject.extend(li)

    def summary(values):
        return {"samples": len(values), "p50_ms": round(percentile(values, 0.50), 3),
                "p95_ms": round(percentile(values, 0.95), 3), "max_ms": round(max(values), 3),
                "mean_ms": round(statistics.fmean(values), 3)}

    return {"board_size": BOARD_SIZE, "pending_before_drain": PENDING,
            "inject_batch": INJECT_BATCH, "samples_per_run": samples, "runs": runs,
            "quiet_path": summary(quiet), "llm_request_quiet": summary(llm_quiet),
            "inject_five": summary(inject), "llm_request_inject": summary(llm_inject)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=200)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    print(json.dumps(bench(samples=args.samples, runs=args.runs), indent=2))
