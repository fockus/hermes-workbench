"""Step records under concurrent writers (REQ-029, REQ-030): every record transition is one locked
read-merge-write with a temporary file of its own, so writers in different processes never lose each
other's fields or fail on a shared temporary name, and a stop is never overwritten by a later pause."""

import json
import os
import subprocess
import sys

from harnessrunner.store import SessionStore

WRITER = """
import json, sys
sys.path[:0] = json.loads(sys.argv[1])
from harnessrunner.store import SessionStore
store = SessionStore()
for n in range(40):
    store.save("t-shared", **{"%s_%d" % (sys.argv[2], n): n})
"""


def test_writers_in_several_processes_lose_no_field_and_never_fail():
    writers = [subprocess.Popen([sys.executable, "-I", "-c", WRITER, json.dumps(sys.path), "w%d" % k],
                                stderr=subprocess.PIPE, text=True) for k in range(4)]

    errors = [proc.communicate(timeout=120)[1] for proc in writers]

    record = SessionStore().load("t-shared")
    assert [proc.returncode for proc in writers] == [0] * 4, errors
    assert {key for key in record if key.startswith("w")} == {"w%d_%d" % (k, n) for k in range(4) for n in range(40)}
    leftovers = [name for name in os.listdir(SessionStore().path("t-shared").parent) if name.endswith(".tmp")]
    assert leftovers == []


def test_a_stopped_record_is_not_overwritten_by_a_guarded_pause():
    store = SessionStore()
    store.save("t-step", state="stopped")

    written = store.save("t-step", unless=("stopped",), state="paused")

    assert written is False and store.load("t-step")["state"] == "stopped"
