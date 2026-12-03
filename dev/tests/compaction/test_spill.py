"""Spill hook (compaction-quality Task 5, REQ-009 / REQ-024 / REQ-025, scenario 4).

Integration-style: the hook is taken from ``compaction.plugin.register`` exactly as Hermes would
get it, and every case runs against a real filesystem under a private ``HERMES_HOME``.
"""
import importlib
import logging
import os
import time
from pathlib import Path

import pytest

DAY = 86400.0
GB = 1024 ** 3


def big_text(n: int, tag: str = "R") -> str:
    out, i = [], 0
    while sum(map(len, out)) < n:
        out.append("%s%06d line of tool output\n" % (tag, i))
        i += 1
    return "".join(out)[:n]


def call(hook, result, session="sess-1", call_id="call_1", tool="terminal"):
    """Invoke the hook with the keyword set Hermes's model_tools passes."""
    return hook(tool_name=tool, args={"command": "cat build.log"}, result=result, task_id="",
                session_id=session, tool_call_id=call_id, turn_id="", api_request_id="",
                conversation_id="", duration_ms=5, status="ok", error_type=None, error_message=None)


class Ctx:
    def __init__(self):
        self.hooks = {}

    def register_hook(self, name, callback, **_):
        self.hooks.setdefault(name, []).append(callback)

    def register_context_engine(self, engine):
        pass


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "hermes"
    path.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(path))
    return path


@pytest.fixture
def spill():
    return importlib.import_module("compaction.plugin.spill")


@pytest.fixture
def hook(home):
    ctx = Ctx()
    importlib.import_module("compaction.plugin").register(ctx)
    hooks = ctx.hooks.get("transform_tool_result") or []
    assert len(hooks) == 1, "register() must add exactly one transform_tool_result hook"
    return hooks[0]


def spilled_path(text: str, home: Path) -> Path:
    root = str(home / "cache" / "recall-spill") + "/"
    token = next(t for t in text.split() if t.startswith(root))
    return Path(token)


def sparse(path: Path, size: int, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size)
    os.utime(path, (mtime, mtime))


def test_spill_50000_char_result_preview_and_private_file(hook, home):
    result = big_text(50000)

    out = call(hook, result)

    path = spilled_path(out, home)
    assert path.parent == home / "cache" / "recall-spill" / "sess-1"
    assert path.name.startswith("call_1-") and path.suffix == ".txt", "named by the call, unique per result"
    assert path.read_text(encoding="utf-8") == result
    assert out.startswith(result[:1500])
    assert result[1500:1600] not in out
    assert len(out) < 1500 + 400
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert path.parent.parent.stat().st_mode & 0o777 == 0o700
    assert sorted(path.parent.iterdir()) == [path]


def test_spill_threshold_4000_kept_4001_spilled(hook, home):
    at_cap, over = big_text(4000, "A"), big_text(4001, "B")

    kept = call(hook, at_cap, call_id="c_at")
    replaced = call(hook, over, call_id="c_over")

    assert kept in (None, at_cap)
    assert spilled_path(replaced, home).read_text(encoding="utf-8") == over
    assert not list((home / "cache" / "recall-spill" / "sess-1").glob("c_at-*.txt"))


def test_spill_non_string_result_left_alone(hook, home):
    assert call(hook, {"output": big_text(9000)}) is None
    assert not (home / "cache" / "recall-spill").exists()


def test_spill_hostile_ids_stay_inside_spill_root(hook, home):
    out = call(hook, big_text(6000), session="../../escape", call_id="../../../owned")

    path = spilled_path(out, home)
    root = (home / "cache" / "recall-spill").resolve()
    assert path.resolve().parent.parent == root
    assert path.is_file()
    assert not (home / "owned.txt").exists() and not (home.parent / "escape").exists()


def test_spill_missing_ids_still_get_distinct_files(hook, home):
    first = spilled_path(call(hook, big_text(6000, "X"), session="", call_id=""), home)
    second = spilled_path(call(hook, big_text(6000, "Y"), session="", call_id=""), home)

    assert first != second
    assert first.read_text(encoding="utf-8").startswith("X") and second.read_text(encoding="utf-8").startswith("Y")


def test_spill_unwritable_folder_keeps_truncated_inline_with_warning(hook, home, caplog):
    (home / "cache").mkdir()
    (home / "cache" / "recall-spill").write_text("not a directory", encoding="utf-8")
    result = big_text(50000)

    with caplog.at_level(logging.WARNING):
        out = call(hook, result)

    assert out.startswith(result[:1500])
    assert len(out) < len(result)
    assert "warning" in out.lower()
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_cleanup_removes_files_older_than_14_days(spill, tmp_path):
    now = time.time()
    old, fresh = tmp_path / "s1" / "old.txt", tmp_path / "s2" / "fresh.txt"
    sparse(old, 10, now - 15 * DAY)
    sparse(fresh, 10, now - 13 * DAY)

    spill.cleanup(tmp_path, now=now)

    assert not old.exists()
    assert fresh.exists()


def test_cleanup_above_2gb_removes_oldest_first(spill, tmp_path):
    now = time.time()
    files = [tmp_path / ("s%d" % (i % 2)) / ("c%d.txt" % i) for i in range(4)]
    for i, f in enumerate(files):
        sparse(f, int(0.6 * GB), now - (4 - i) * DAY)

    spill.cleanup(tmp_path, now=now)

    assert [f.exists() for f in files] == [False, True, True, True]


def test_cleanup_missing_root_is_noop(spill, tmp_path):
    spill.cleanup(tmp_path / "absent", now=time.time())


def test_spill_write_enforces_retention_across_sessions(hook, home):
    stale = home / "cache" / "recall-spill" / "old-session" / "call_x.txt"
    sparse(stale, 10, time.time() - 20 * DAY)

    out = call(hook, big_text(6000))

    assert spilled_path(out, home).is_file()
    assert not stale.exists()


def test_write_shared_entry_returns_private_file_in_session_folder(spill, home):
    text = big_text(500)

    path = spill.write(text, session_id="code-sess", name="result_1")

    assert path.parent == home / "cache" / "recall-spill" / "code-sess"
    assert path.name.startswith("result_1-") and path.suffix == ".txt"
    assert path.read_text(encoding="utf-8") == text
    assert path.stat().st_mode & 0o777 == 0o600


def test_spill_read_file_result_left_alone(hook, home):
    # stock Hermes pins read_file (tools/budget_config.py): spilling it would loop read → spill → read
    assert call(hook, big_text(9000), tool="read_file") is None
    assert not (home / "cache" / "recall-spill").exists()


def test_spill_suppressed_block_leaves_results_alone(hook, home):
    # code-mode shapes nested results itself (REQ-015); its bridge runs nested calls inside suppressed()
    from compaction.plugin import spill

    with spill.suppressed():
        assert call(hook, big_text(9000)) is None
    assert call(hook, big_text(9000), call_id="after") is not None


def test_spill_codemode_result_left_alone(hook, home):
    # code-mode's own output is shaped JSON with its own spill; a preview would break the JSON
    assert call(hook, big_text(9000), tool="codemode") is None
