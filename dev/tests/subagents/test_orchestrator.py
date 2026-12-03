"""Task 7: Orchestrator brick, SOUL block, console injection and stale-console reminder
(REQ-005..007), with a temporary HERMES_HOME and Hermes' own hook dispatch (`sa_fakes.StockHooks`)."""

import os
import sys
import time
import types

import pytest
from sa_fakes import StockHooks

BOT = "bot-session"
HANDLERS = {"on_session_start": "on_session_start", "post_compaction": "post_compaction",
            "pre_llm_call": "pre_llm_call", "subagent_start": "subagent_event", "subagent_stop": "subagent_event"}


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "project"
    (folder / ".memory-bank").mkdir(parents=True)
    return folder


@pytest.fixture
def make(hermes, project, monkeypatch):
    """``make(children=())`` -> hooks with a fresh Orchestrator for the project's session."""
    from subagents.orchestrator import Orchestrator

    def build(children=()):
        orchestrator = Orchestrator(cwd=lambda: str(project), is_child=lambda session: session in children)
        hooks = StockHooks(monkeypatch)
        for hook, handler in HANDLERS.items():
            hooks.add(hook, getattr(orchestrator, handler))
        return hooks

    return build


def _console(project, text):
    path = project / ".memory-bank" / "orchestrator-console.md"
    path.write_text(text, encoding="utf-8")
    return path


def _context(hooks, session=BOT, text="hi", first=False):
    return "\n".join(r["context"] for r in hooks.user_turn(session, text, first=first) if isinstance(r, dict))


def _start(hooks, session=BOT):
    hooks.fire("on_session_start", session_id=session, model="m", platform="cli")


def _child_returns(hooks, n, parent=BOT):
    for i in range(n):
        hooks.fire("subagent_start", parent_session_id=parent, parent_turn_id="t1", parent_subagent_id=None,
                   child_session_id="c%d" % i, child_subagent_id="sa-%d" % i, child_role="leaf", child_goal="g")
        hooks.fire("subagent_stop", parent_session_id=parent, parent_turn_id="t1", child_session_id="c%d" % i,
                   child_role="leaf", child_summary="done", child_status="completed", tool_call_history=[],
                   duration_ms=5)


def test_brick_carries_the_delegation_verification_and_console_rules_between_markers(hermes):
    from subagents.orchestrator import BLOCK_END, BLOCK_START, render_soul_brick

    brick = render_soul_brick()

    assert brick.startswith(BLOCK_START) and brick.endswith(BLOCK_END)
    assert all(word in brick.lower() for word in ("delegate_task", "verif", "orchestrator-console.md"))
    assert brick == render_soul_brick()


def test_block_is_inserted_once_and_keeps_the_users_soul(make, isolated_home):
    from subagents.orchestrator import render_soul_brick

    soul = isolated_home / "SOUL.md"
    soul.write_text("# My soul\nBe kind to the user.\n", encoding="utf-8")
    hooks = make()

    _start(hooks)
    _start(hooks, "other-session")

    text = soul.read_text(encoding="utf-8")
    assert text.startswith("# My soul\nBe kind to the user.\n")
    assert text.count(render_soul_brick()) == 1


def test_changed_block_is_rewritten_and_an_unchanged_one_left_alone(make, isolated_home):
    from subagents.orchestrator import BLOCK_END, BLOCK_START, render_soul_brick

    soul = isolated_home / "SOUL.md"
    soul.write_text("Intro\n\n%s\nOLD RULES\n%s\n\nOutro\n" % (BLOCK_START, BLOCK_END), encoding="utf-8")
    _start(make())
    text = soul.read_text(encoding="utf-8")
    assert "OLD RULES" not in text and render_soul_brick() in text
    assert text.startswith("Intro\n\n") and text.endswith("\n\nOutro\n")

    os.utime(soul, (1_000_000, 1_000_000))
    _start(make())
    assert soul.stat().st_mtime == 1_000_000 and soul.read_text(encoding="utf-8") == text


def test_soul_built_by_the_composer_or_missing_is_never_written(make, isolated_home):
    soul = isolated_home / "SOUL.md"
    composed = "<!-- soul-composer: build abc123 -->\n# Composed\n"
    soul.write_text(composed, encoding="utf-8")
    _start(make())
    assert soul.read_text(encoding="utf-8") == composed

    soul.unlink()
    _start(make())
    assert not soul.exists()


def test_console_is_injected_after_start_and_after_compaction_only(make, project):
    _console(project, "# Console HEAD-MARK\ntrack A running\n")
    hooks = make()
    _start(hooks)

    assert "HEAD-MARK" in _context(hooks, first=True)
    assert "HEAD-MARK" not in _context(hooks, text="next")
    hooks.fire("post_compaction", session_id=BOT, old_session_id="old", kind="auto", reason="window")
    assert "HEAD-MARK" in _context(hooks, text="after")
    assert "HEAD-MARK" not in _context(hooks, text="later")


def test_console_is_capped_at_40_lines_and_4000_bytes_with_one_overflow_note(make, project):
    _console(project, "# Console HEAD\n" + "track line\n" * 900 + "TAIL\n")
    hooks = make()
    _start(hooks)
    by_lines = _context(hooks, first=True)

    _console(project, "# Console HEAD\n" + "ы" * 6000 + "\nTAIL\n")
    hooks.fire("post_compaction", session_id=BOT, old_session_id="old", kind="auto", reason="window")
    by_bytes = _context(hooks)

    for text in (by_lines, by_bytes):  # the whole console as returned, overflow note included (orchestrator.py:100)
        note = text.rsplit("\n", 1)[1]
        assert "HEAD" in text and "TAIL" not in text
        assert len(text.encode("utf-8")) <= 4000 and len(text.splitlines()) <= 40
        assert "truncated" in note and "orchestrator-console.md" in note


def test_console_comes_from_the_memory_bank_plugins_resolver(make, tmp_path, monkeypatch):
    bank = tmp_path / "profile-bank"
    bank.mkdir()
    (bank / "orchestrator-console.md").write_text("# Console FROM-RESOLVER\n", encoding="utf-8")
    seen = []
    plugin = types.SimpleNamespace(resolve_bank=lambda cwd: (seen.append(cwd), (bank, "general"))[1])
    monkeypatch.setitem(sys.modules, "hermes_plugins.memory_bank", plugin)
    hooks = make()
    _start(hooks)

    assert "FROM-RESOLVER" in _context(hooks, first=True)
    assert seen and seen[-1].endswith("project")


def test_a_world_writable_project_bank_is_still_the_bots_bank(make, project):
    """AGR-022: a single-user workstation; the folder's mode is not a trust signal."""
    _console(project, "# Console SHARED\n")
    (project / ".memory-bank").chmod(0o777)
    hooks = make()
    _start(hooks)

    assert "SHARED" in _context(hooks, first=True)


def test_child_sessions_get_neither_console_nor_soul_sync(make, project, isolated_home):
    _console(project, "# Console HEAD-MARK\n")
    soul = isolated_home / "SOUL.md"
    soul.write_text("# Soul\n", encoding="utf-8")
    hooks = make(children={"child-1"})
    _start(hooks, "child-1")

    assert _context(hooks, session="child-1", first=True) == ""
    assert soul.read_text(encoding="utf-8") == "# Soul\n"


def test_two_returns_without_a_console_change_give_one_reminder_then_none_after_an_update(make, project):
    console = _console(project, "# Console\nnothing running\n")
    old = time.time() - 60
    os.utime(console, (old, old))
    hooks = make()
    _start(hooks)
    _context(hooks, first=True)

    _child_returns(hooks, 2)
    reminder = [ln for ln in _context(hooks, text="status?").splitlines() if "console" in ln.lower()]
    assert len(reminder) == 1 and "orchestrator-console.md" in reminder[0]
    assert _context(hooks, text="and?") == ""

    _child_returns(hooks, 1)
    console.write_text("# Console\nupdated\n", encoding="utf-8")
    later = time.time() + 30
    os.utime(console, (later, later))
    assert _context(hooks, text="now?") == ""


def test_a_console_unreadable_at_the_first_call_is_injected_at_the_next_one(make, project):
    console = _console(project, "# Console RETRY-HEAD\n")
    hooks = make()
    _start(hooks)
    console.chmod(0)
    try:
        missed = _context(hooks, first=True)
    finally:
        console.chmod(0o600)

    assert "RETRY-HEAD" not in missed and "RETRY-HEAD" in _context(hooks)


def _off_hooks(monkeypatch, project):
    from subagents.orchestrator import Orchestrator

    orchestrator = Orchestrator(cwd=lambda: str(project), enabled=False)
    hooks = StockHooks(monkeypatch)
    for hook, handler in HANDLERS.items():
        hooks.add(hook, getattr(orchestrator, handler))
    return hooks


def test_mode_off_writes_no_block_into_the_soul(hermes, monkeypatch, project, isolated_home):
    soul = isolated_home / "SOUL.md"
    soul.write_text("# My soul\nBe kind to the user.\n", encoding="utf-8")

    _start(_off_hooks(monkeypatch, project))

    assert soul.read_text(encoding="utf-8") == "# My soul\nBe kind to the user.\n"


def test_mode_off_removes_only_the_marked_block_and_keeps_every_other_byte(hermes, monkeypatch, project,
                                                                           isolated_home):
    from subagents.orchestrator import BLOCK_END, BLOCK_START

    soul = isolated_home / "SOUL.md"
    soul.write_bytes(b"\xef\xbb\xbfIntro\r\n\r\n" + ("%s\r\nOLD RULES\r\n%s\r\n" % (BLOCK_START, BLOCK_END)).encode()
                     + b"\r\nOutro\r\n")

    _start(_off_hooks(monkeypatch, project))

    assert soul.read_bytes() == b"\xef\xbb\xbfIntro\r\n\r\n\r\nOutro\r\n"


def test_mode_off_injects_neither_console_nor_reminder(hermes, monkeypatch, project):
    _console(project, "# Console HEAD-MARK\ntrack A running\n")
    hooks = _off_hooks(monkeypatch, project)
    _start(hooks)
    _child_returns(hooks, 2)

    assert _context(hooks, first=True) == ""
    hooks.fire("post_compaction", session_id=BOT, old_session_id=BOT, platform="cli")
    assert _context(hooks, text="after") == ""


def test_mode_off_with_a_marker_free_soul_takes_no_lock(hermes, monkeypatch, project, isolated_home):
    from subagents.soul import lock_path

    soul = isolated_home / "SOUL.md"
    soul.write_text("# My soul\n", encoding="utf-8")

    _start(_off_hooks(monkeypatch, project))

    assert not lock_path(soul).exists() and soul.read_text(encoding="utf-8") == "# My soul\n"
