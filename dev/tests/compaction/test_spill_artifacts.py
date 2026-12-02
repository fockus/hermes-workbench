"""judge-C G6 (D-C5): a spill artifact is one unit. A sidecar is written and read only for a call id; the body
is the single publication point (its sidecar exists before it does); cleanup evicts whole artifacts; a
lookup never changes a folder's mode. The real spill hook writes into a private ``HERMES_HOME`` (conftest).
"""
import json
import os
import stat

from compaction.plugin import errortail, spill, spillfs

FAILED = json.dumps({"output": "x" * 6000 + "\nE   LAST-LINE", "exit_code": 1})


def spilled(session_id, call_id, result=FAILED):
    preview = spill.transform_tool_result(result=result, session_id=session_id, tool_call_id=call_id,
                                          tool_name="terminal")
    return preview, errortail.SPILL_PATH.search(preview).group(1)


def pairs(folder):
    names = set(os.listdir(folder))
    bodies = {n[:-4] for n in names if n.endswith(".txt") and not n.endswith(spill.TAIL_SUFFIX)}
    tails = {n[:-len(spill.TAIL_SUFFIX)] for n in names if n.endswith(spill.TAIL_SUFFIX)}
    return bodies, tails


def test_a_result_without_a_call_id_gets_no_sidecar_and_keeps_its_in_context_status():
    preview, path = spilled("art-noid", "")

    assert preview.rstrip().split(" Full output: ")[0].endswith("status: failed]")
    assert pairs(os.path.dirname(path))[1] == set(), "no sidecar"
    assert spill.tail_for(path, session_id="art-noid", call_id="") is None


class Killed(BaseException):
    """The writer dies here: nothing after this point of it runs, its own cleanup included."""


def test_a_kill_between_the_writes_leaves_no_body_without_its_sidecar():
    real_replace, real_unlink, renames = os.replace, os.unlink, []

    def replace(*args, **kwargs):
        renames.append(args)
        if len(renames) == 2:
            os.unlink = lambda *a, **k: None  # a killed process removes nothing
            raise Killed()
        return real_replace(*args, **kwargs)

    os.replace = replace
    try:
        spilled("art-kill", "c1")
    except Killed:
        pass
    finally:
        os.replace, os.unlink = real_replace, real_unlink

    bodies, tails = pairs(spill.spill_root() / "art-kill")
    assert len(renames) == 2 and bodies <= tails, "a published body always has its sidecar"


def test_cleanup_evicts_a_body_and_its_sidecar_together(monkeypatch):
    _, old = spilled("art-old", "c1")
    stamp = os.stat(old).st_mtime - 100
    for name in os.listdir(os.path.dirname(old)):
        os.utime(os.path.join(os.path.dirname(old), name), (stamp, stamp))
    os.utime(old, (stamp - 10, stamp - 10))  # the body older than its sidecar
    size = sum(os.stat(os.path.join(os.path.dirname(old), n)).st_size for n in os.listdir(os.path.dirname(old)))
    monkeypatch.setattr(spill, "CAP_BYTES", size + 2000)  # room for one artifact

    spilled("art-new", "c2")

    assert pairs(os.path.dirname(old)) == (set(), set()), "the old artifact went whole"


def test_a_lookup_never_changes_a_folder_mode_and_refuses_an_open_one():
    _, path = spilled("art-mode", "c1")
    folder = os.path.dirname(path)
    os.chmod(folder, 0o755)

    assert spill.tail_for(path, session_id="art-mode", call_id="c1") is None
    assert stat.S_IMODE(os.stat(folder).st_mode) == 0o755


def test_the_sidecar_is_still_read_for_its_own_call():
    _, path = spilled("art-ok", "c1")

    assert "LAST-LINE" in (spill.tail_for(path, session_id="art-ok", call_id="c1") or "")
    assert spillfs.artifact(os.path.basename(path))


def test_a_reader_bound_to_no_session_reads_no_sidecar():
    """D-C5 / AGR-019: the unbound-reader exception is deleted; the frozen REQ-011 check binds its engine."""
    _, path = spilled("art-bound", "c1")

    assert spill.tail_for(path, session_id="", call_id="c1") is None
    assert spill.tail_for(path, session_id=None, call_id="c1") is None


def test_a_dot_dot_component_reads_nothing_and_changes_no_parent_mode():
    _, path = spilled("art-dots", "c1")
    root = spill.spill_root()
    os.chmod(root.parent, 0o755)
    before = {p: stat.S_IMODE(os.stat(p).st_mode) for p in (root, root.parent, root.parent.parent)}
    dotted = str(root / ".." / os.path.basename(path))

    assert spill.tail_for(dotted, session_id="..", call_id="c1") is None
    assert spill.tail_for(dotted, session_id="", call_id="c1") is None
    assert {p: stat.S_IMODE(os.stat(p).st_mode) for p in before} == before
