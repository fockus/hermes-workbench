"""Notify-enabled hook bench: the cost a failing child adds to ``subagent_stop``.

Both paths stop a ``failed`` child on a board at ``--size`` entries; the only difference is the
notifier:

* ``notify_off`` — a notifier with ``enabled: false``: the board write only;
* ``notify_on``  — the default notifier: the board write plus the filter, the token bucket and the
  enqueue. The HTTP seam sleeps 50 ms, so a measurement that included the send would show it: the
  send must happen on the notifier's own daemon thread, never on the hook thread.

Run from the plugin dir:
    TMPDIR="$TMPDIR" python3 tests/bench_notify.py --samples 100 --runs 3

Prints one JSON document with p50/p95/max milliseconds per path plus how many seam calls were
counted (a slow seam drops queue overflow by design, which is why the count trails the samples).
"""

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import support  # noqa: E402 - the path above makes the sibling module importable

SEAM_SLEEP = 0.05  # a slow Bot API call: 50 ms
# A token-shaped value so the sender really reaches the seam; it never leaves this process.
BENCH_TOKEN = "867530912:AAFakeTokenValueThatMustNeverLeak0123456789"


def percentile(values, fraction):
    ordered = sorted(values)
    index = min(max(int(round(fraction * len(ordered))) - 1, 0), len(ordered) - 1)
    return ordered[index]


def _entry(key, index, base):
    stamp = (base + timedelta(seconds=index)).isoformat(timespec="seconds")
    return {"agent_id": key, "kind": "subagent", "parent_id": "", "parent_session_id": "",
            "parent_subagent_id": "", "session_id": key, "subagent_id": key, "role": "leaf",
            "task": "seeded task %d" % index, "status": "completed", "platform": "cli",
            "profile": "default", "project": "", "created_at": stamp, "updated_at": stamp,
            "stopped_at": stamp, "duration_ms": 1, "summary": "seeded", "transcript_path": "",
            "step_path": ""}


def seed(board, size):
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    board.path.parent.mkdir(parents=True, exist_ok=True)
    board.path.write_text(json.dumps({
        "version": 1, "updated_at": "",
        "agents": {"seed-%04d" % i: _entry("seed-%04d" % i, i, base) for i in range(size)}}), "utf-8")


def measure(plugin, size, samples, notify_mod):
    """One run: a silent notifier and an opted-in one behind the same slow HTTP seam."""
    board = plugin.registry.Board(Path(tempfile.mkdtemp()) / "agents")
    calls = []

    def slow(url, data, timeout):
        calls.append(1)
        time.sleep(SEAM_SLEEP)

    notify_mod._post = slow
    try:
        seed(board, size)
        quiet = notify_mod.Notifier(notify_mod.NotifyConfig.from_mapping({"enabled": False}))
        loud = notify_mod.Notifier(notify_mod.NotifyConfig.from_mapping(
            {"enabled": True, "chat_id": 12345, "max_per_hour": 1000}))
        off, on = [], []
        for i in range(samples):
            for notifier, bucket in ((quiet, off), (loud, on)):
                hooks = plugin.Hooks(support.FakeCtx(), board, notifier=notifier)
                hooks.subagent_start(**support.start_payload(child_subagent_id="bench-sub",
                                                              child_session_id="bench-sess",
                                                              child_goal="bench %d" % i))
                payload = support.stop_payload(child_session_id="bench-sess", child_status="failed",
                                               child_summary="boom %d" % i)
                started = time.perf_counter()
                hooks.subagent_stop(**payload)
                bucket.append((time.perf_counter() - started) * 1000)
        loud.flush(10)
        return off, on, len(calls)
    finally:
        import shutil
        shutil.rmtree(str(board.root.parent), ignore_errors=True)


def summary(values):
    return {"samples": len(values), "p50_ms": round(percentile(values, 0.50), 3),
            "p95_ms": round(percentile(values, 0.95), 3), "max_ms": round(max(values), 3),
            "mean_ms": round(statistics.fmean(values), 3)}


def bench(sizes=(100, 2000), samples=100, runs=3):
    plugin = support.load()
    notify_mod = plugin.notify
    os.environ[notify_mod.TOKEN_ENV] = BENCH_TOKEN
    try:
        result = {"samples_per_run": samples, "runs": runs, "seam_sleep_ms": SEAM_SLEEP * 1000,
                  "sizes": {}}
        for size in sizes:
            off, on, calls = [], [], 0
            for _run in range(runs):
                run_off, run_on, run_calls = measure(plugin, size, samples, notify_mod)
                off.extend(run_off)
                on.extend(run_on)
                calls += run_calls
            result["sizes"][str(size)] = {"notify_off": summary(off), "notify_on": summary(on),
                                          "seam_calls": calls}
        return result
    finally:
        os.environ.pop(notify_mod.TOKEN_ENV, None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", default="100,2000")
    parser.add_argument("--samples", type=int, default=100)
    parser.add_argument("--runs", type=int, default=3)
    args = parser.parse_args()
    sizes = tuple(int(part) for part in args.sizes.split(","))
    print(json.dumps(bench(sizes=sizes, samples=args.samples, runs=args.runs), indent=2))
