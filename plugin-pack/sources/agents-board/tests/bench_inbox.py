"""pre_llm_call inbox-delivery bench: board at 2000 entries, inbox with pending lines.

Two paths are measured around the public hook callback only:

* ``quiet``  — the read position is current (one stat of the inbox plus the position read; nothing
  to deliver — the inbox itself is never opened);
* ``inject`` — five new messages before each call (the full read + frame + position advance).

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
        return quiet, inject
    finally:
        import shutil
        shutil.rmtree(str(board.root.parent), ignore_errors=True)


def bench(samples=200, runs=3):
    plugin = support.load()
    quiet, inject = [], []
    for _ in range(runs):
        q, i = run(plugin, samples)
        quiet.extend(q)
        inject.extend(i)

    def summary(values):
        return {"samples": len(values), "p50_ms": round(percentile(values, 0.50), 3),
                "p95_ms": round(percentile(values, 0.95), 3), "max_ms": round(max(values), 3),
                "mean_ms": round(statistics.fmean(values), 3)}

    return {"board_size": BOARD_SIZE, "pending_before_drain": PENDING,
            "inject_batch": INJECT_BATCH, "samples_per_run": samples, "runs": runs,
            "quiet_path": summary(quiet), "inject_five": summary(inject)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--samples", type=int, default=200)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    print(json.dumps(bench(samples=args.samples, runs=args.runs), indent=2))
