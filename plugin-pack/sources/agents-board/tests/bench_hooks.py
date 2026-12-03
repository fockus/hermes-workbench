"""Controlled hook-latency bench: all six hooks against a board seeded to a fixed size.

Each sample runs one subagent and one session lifecycle on stable ids (``bench-sub``/``bench-session``),
so the board grows by exactly two entries while it is under the cap. At ``size=2000`` it stays at
``MAX_ENTRIES`` instead: the oldest finished seed entries are pruned to make room and the two live
entries are never pruned. Timings are taken around the public hook callbacks only; seeding is not
measured.

Run (from the plugin dir):
    TMPDIR="$TMPDIR" python3 tests/bench_hooks.py --sizes 100,2000 --samples 100 --runs 3

Prints one JSON document: per size and hook, p50/p95/max over runs x samples milliseconds.
"""

import argparse
import json
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import support  # noqa: E402 - the path above makes the sibling module importable

HOOKS = ("subagent_start", "subagent_stop", "on_session_start", "on_session_open",
         "on_session_end", "on_session_finalize")


def percentile(values, fraction):
    ordered = sorted(values)
    index = min(max(int(round(fraction * len(ordered))) - 1, 0), len(ordered) - 1)
    return ordered[index]


def _entry(key, index, base):
    stamp = (base + timedelta(seconds=index)).isoformat(timespec="seconds")
    return {
        "agent_id": key, "kind": "subagent", "parent_id": "", "parent_session_id": "",
        "parent_subagent_id": "", "session_id": key, "subagent_id": key, "role": "leaf",
        "task": "seeded task %d" % index, "status": "completed", "platform": "cli",
        "profile": "default", "project": "", "created_at": stamp, "updated_at": stamp,
        "stopped_at": stamp, "duration_ms": 1, "summary": "seeded", "transcript_path": "",
        "step_path": "",
    }


def seed(board, size):
    """Write ``size`` finished entries directly: seeding must not be part of the measured samples."""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    board.path.parent.mkdir(parents=True, exist_ok=True)
    board.path.write_text(json.dumps({
        "version": 1, "updated_at": "", "agents": {"seed-%04d" % i: _entry("seed-%04d" % i, i, base)
                                                    for i in range(size)},
    }), "utf-8")


def measure(plugin, size, samples):
    """One run: returns {hook: [ms, ...]} and the board's entry count at the end."""
    board = plugin.registry.Board(Path(tempfile.mkdtemp(dir=None)) / "agents")
    try:
        seed(board, size)
        hooks = plugin.Hooks(support.FakeCtx(), board)
        timings = {name: [] for name in HOOKS}
        for i in range(samples):
            payload = support.start_payload(child_subagent_id="bench-sub", child_session_id="bench-sess",
                                            child_goal="bench %d" % i)
            started = time.perf_counter()
            hooks.subagent_start(**payload)
            timings["subagent_start"].append((time.perf_counter() - started) * 1000)

            payload = support.stop_payload(child_session_id="bench-sess", child_summary="done %d" % i)
            started = time.perf_counter()
            hooks.subagent_stop(**payload)
            timings["subagent_stop"].append((time.perf_counter() - started) * 1000)

            started = time.perf_counter()
            hooks.on_session_start(session_id="bench-session", model="bench-model", platform="bench")
            timings["on_session_start"].append((time.perf_counter() - started) * 1000)

            started = time.perf_counter()
            hooks.on_session_open(session_id="bench-session", platform="bench")
            timings["on_session_open"].append((time.perf_counter() - started) * 1000)

            started = time.perf_counter()
            hooks.on_session_end(session_id="bench-session", completed=True, platform="bench")
            timings["on_session_end"].append((time.perf_counter() - started) * 1000)

            started = time.perf_counter()
            hooks.on_session_finalize(session_id="bench-session", platform="bench")
            timings["on_session_finalize"].append((time.perf_counter() - started) * 1000)
        end_entries = len(board.read()["agents"])
        return timings, end_entries
    finally:
        import shutil
        shutil.rmtree(str(board.root.parent), ignore_errors=True)


def bench(sizes=(100, 2000), samples=100, runs=3):
    plugin = support.load()
    result = {"samples_per_run": samples, "runs": runs, "sizes": {}}
    for size in sizes:
        collected = {name: [] for name in HOOKS}
        end_entries = None
        for _run in range(runs):
            timings, end_entries = measure(plugin, size, samples)
            for name in HOOKS:
                collected[name].extend(timings[name])
        hooks = {}
        for name in HOOKS:
            values = collected[name]
            hooks[name] = {
                "samples": len(values),
                "p50_ms": round(percentile(values, 0.50), 3),
                "p95_ms": round(percentile(values, 0.95), 3),
                "max_ms": round(max(values), 3),
                "mean_ms": round(statistics.fmean(values), 3),
            }
        result["sizes"][str(size)] = {"start_entries": size, "end_entries": end_entries, "hooks": hooks}
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", default="100,2000")
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    sizes = tuple(int(part) for part in args.sizes.split(","))
    print(json.dumps(bench(sizes=sizes, samples=args.samples, runs=args.runs), indent=2))
