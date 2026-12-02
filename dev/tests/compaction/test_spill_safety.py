"""Spill folders are opened without following links, work happens relative to verified descriptors, and
cleanup removes only spill artifacts (Astra review round 1: blocker 3, spill majors).

The real hook from ``compaction.plugin.register`` writes into a private ``HERMES_HOME`` (conftest).
Links and foreign files are planted the way another local user or a stale tool could plant them.
"""
import os
import time

import cq_contract as cq
from cq_int_world import Session

import compaction.plugin
from compaction.plugin import spill

BIG = "x" * 6000
DAY = 86400


def session(sid="safe-s1"):
    ctx = cq.FakeContext()
    compaction.plugin.register(ctx)
    return Session(ctx, sid)


def outside(tmp_path):
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "victim.txt").write_text("keep me")
    old = time.time() - 30 * DAY
    os.utime(target / "victim.txt", (old, old))
    return target


def test_a_linked_spill_root_is_refused_and_nothing_is_written_through_it(tmp_path):
    target = outside(tmp_path)
    spill.spill_root().parent.mkdir(parents=True)
    spill.spill_root().symlink_to(target, target_is_directory=True)
    s = session()

    s.tool("terminal", {"command": "make"}, BIG)

    assert "spill warning" in s.messages[-1]["content"]
    assert sorted(p.name for p in target.iterdir()) == ["victim.txt"], "nothing written or removed through the link"


def test_a_linked_session_folder_is_refused(tmp_path):
    target = outside(tmp_path)
    spill.spill_root().mkdir(parents=True)
    (spill.spill_root() / "safe-s1").symlink_to(target, target_is_directory=True)
    s = session()

    s.tool("terminal", {"command": "make"}, BIG)

    assert "spill warning" in s.messages[-1]["content"]
    assert sorted(p.name for p in target.iterdir()) == ["victim.txt"]


def test_cleanup_follows_no_link_and_removes_only_spill_artifacts(tmp_path):
    target = outside(tmp_path)
    root = spill.spill_root()
    (root / "s").mkdir(parents=True)
    old = time.time() - 30 * DAY
    for name in ("call-1.txt", ".tmp.part", "notes.md"):
        (root / "s" / name).write_text("old")
        os.utime(root / "s" / name, (old, old))
    (root / "linked").symlink_to(target, target_is_directory=True)
    (root / "s" / "link.txt").symlink_to(target / "victim.txt")

    removed = spill.cleanup(root)

    assert sorted(p.name for p in removed) == [".tmp.part", "call-1.txt"]
    assert (root / "s" / "notes.md").exists(), "not a spill artifact"
    assert (target / "victim.txt").read_text() == "keep me", "a link is never followed"


def test_cleanup_of_a_linked_root_removes_nothing(tmp_path):
    target = outside(tmp_path)
    (target / "s").mkdir()
    (target / "s" / "old.txt").write_text("old")
    old = time.time() - 30 * DAY
    os.utime(target / "s" / "old.txt", (old, old))
    (tmp_path / "root-link").symlink_to(target, target_is_directory=True)

    assert spill.cleanup(tmp_path / "root-link") == []
    assert (target / "s" / "old.txt").exists()


def test_two_results_of_one_call_id_get_two_whole_files():
    s = session("safe-dup")
    for text in ("A" * 6000, "B" * 6000):
        s.messages.append(cq.tool_call("same", "terminal", {"command": "make"}))
        out = s.spill(result=text, session_id="safe-dup", tool_call_id="same", tool_name="terminal")
        s.messages.append(cq.tool_result("same", out))

    paths = [cq.spill_path_in(m["content"], spill.spill_root().parents[1]) for m in s.messages[-3::2]]
    assert len(set(paths)) == 2
    assert sorted(p.read_text()[0] for p in paths) == ["A", "B"]


def test_an_output_larger_than_the_cap_is_rejected_before_anything_is_evicted(monkeypatch):
    kept = spill.spill_root() / "other" / "kept.txt"
    kept.parent.mkdir(parents=True)
    kept.write_text("k" * 900)
    monkeypatch.setattr(spill, "CAP_BYTES", 5000)
    s = session("safe-cap")

    s.tool("terminal", {"command": "make"}, BIG)

    assert "spill warning" in s.messages[-1]["content"]
    assert kept.exists(), "an artifact that cannot fit never evicts others"
    assert not (spill.spill_root() / "safe-cap").exists() or not list((spill.spill_root() / "safe-cap").iterdir())
