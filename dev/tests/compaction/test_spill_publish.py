"""Spill publication and reading, Astra review round 2: the path is walked from the trusted Hermes home,
artifact names carry digests of the full session and call ids (checked as whole names), a result's body
and failure tail are budgeted and published as one unit, the tail keeps its newest bytes as valid UTF-8,
and a sidecar is read without blocking. The real spill hook writes into a private ``HERMES_HOME`` (conftest).
"""
import json
import os
import threading

import cq_contract as cq
import pytest
from cq_int_world import Session

import compaction.plugin
from compaction.plugin import errortail, spill, spillfs

BIG = "x" * 6000


def session(sid):
    ctx = cq.FakeContext()
    compaction.plugin.register(ctx)
    return Session(ctx, sid)


def test_a_linked_cache_folder_is_refused_and_nothing_is_written_through_it(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    home = spill.spill_root().parents[1]
    home.mkdir(parents=True, exist_ok=True)
    (home / "cache").symlink_to(target, target_is_directory=True)
    s = session("pub-link")

    s.tool("terminal", {"command": "make"}, BIG)

    assert "spill warning" in s.messages[-1]["content"]
    assert list(target.iterdir()) == [], "nothing created through the linked cache folder"
    assert spill.cleanup(spill.spill_root()) == []


@pytest.mark.parametrize("ids", [(("s/1", "c"), ("s_1", "c")), (("s1", "call_1"), ("s1", "call_10"))],
                         ids=["sessions that normalise alike", "a call id that prefixes another"])
def test_a_sidecar_is_read_only_for_the_exact_session_and_call_that_spilled_it(ids):
    (owner_session, owner_call), (other_session, other_call) = ids
    failed = json.dumps({"output": "x" * 6000 + "\nE   NEEDLE-OWNER", "exit_code": 1})
    preview = spill.transform_tool_result(result=failed, session_id=owner_session, tool_call_id=owner_call,
                                          tool_name="terminal")
    path = errortail.SPILL_PATH.search(preview).group(1)

    assert "NEEDLE-OWNER" in (spill.tail_for(path, session_id=owner_session, call_id=owner_call) or "")
    assert spill.tail_for(path, session_id=other_session, call_id=other_call) is None


def test_a_body_and_tail_over_the_cap_together_are_refused_before_any_eviction(monkeypatch):
    older = session("pub-old")
    older.tool("terminal", {"command": "make"}, "o" * 5000)
    monkeypatch.setattr(spill, "CAP_BYTES", 9000)
    failed = json.dumps({"output": "e" * 8500, "exit_code": 1})  # body fits alone, body + tail does not

    shown = spill.transform_tool_result(result=failed, session_id="pub-new", tool_call_id="c9", tool_name="terminal")

    assert "spill warning" in shown
    assert list((spill.spill_root() / "pub-old").glob("*.txt")), "the older output was not evicted"
    assert not (spill.spill_root() / "pub-new").exists() or not list((spill.spill_root() / "pub-new").iterdir())


def test_a_failed_sidecar_write_leaves_no_unpublished_body(monkeypatch):
    real = spillfs._write_new

    def failing(folder_fd, final, data):
        if final.endswith(spill.TAIL_SUFFIX):
            raise OSError(28, "No space left on device")
        real(folder_fd, final, data)

    monkeypatch.setattr(spillfs, "_write_new", failing)
    shown = spill.transform_tool_result(result=json.dumps({"output": BIG, "exit_code": 1}), session_id="pub-half",
                                        tool_call_id="c1", tool_name="terminal")

    assert "spill warning" in shown
    assert list((spill.spill_root() / "pub-half").iterdir()) == []


def test_the_tail_byte_cap_keeps_the_newest_bytes_as_valid_utf8(monkeypatch):
    monkeypatch.setattr(spill, "TAIL_READ_CAP", 1000)
    lines = "\n".join("ошибка строка %03d" % i for i in range(30)) + "\nNEWEST-ДИАГНОЗ"
    preview = spill.transform_tool_result(result=json.dumps({"output": "x" * 5000 + "\n" + lines, "exit_code": 1}),
                                          session_id="pub-utf", tool_call_id="c1", tool_name="terminal")
    path = errortail.SPILL_PATH.search(preview).group(1)
    sidecar = os.path.join(os.path.dirname(path), os.path.basename(path)[:-4] + spill.TAIL_SUFFIX)

    data = open(sidecar, "rb").read()
    assert len(data) <= 1000 and data.decode("utf-8").endswith("NEWEST-ДИАГНОЗ")


def test_a_fifo_in_place_of_a_sidecar_is_refused_without_blocking():
    preview = spill.transform_tool_result(result=json.dumps({"output": BIG, "exit_code": 1}), session_id="pub-fifo",
                                          tool_call_id="c1", tool_name="terminal")
    path = errortail.SPILL_PATH.search(preview).group(1)
    sidecar = path[:-4] + spill.TAIL_SUFFIX
    os.unlink(sidecar)
    os.mkfifo(sidecar, 0o600)

    got = []
    reader = threading.Thread(target=lambda: got.append(spill.tail_for(path, session_id="pub-fifo", call_id="c1")),
                              daemon=True)
    reader.start()
    reader.join(5)
    assert got == [None], "refused at once, not blocked on the FIFO"
