"""The uc relay path (REQ-021) when the board cannot be written from where `uc` runs: the relay line carries only
masked text, only Codex (whose adapter reads relay lines) gets a relay nonce, and a relayed operation lands on the
board of the step's hook, not on whatever board the runner process points at later."""

import json

import pytest
from hr_steps import kanban_task, make_spec

from harnessrunner import uc, ucbridge

SECRET = "sk-ant-api03-RELAYSECRETRELAYSECRET0000000000"


def run_uc(monkeypatch, capsys, env: dict, argv: list[str]) -> tuple[int, str, str]:
    """`uc <argv>` in-process with the hook's env, the board refusing every write (busy or out of the sandbox)."""
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    if "HR_UC_RELAY" not in env:
        monkeypatch.delenv("HR_UC_RELAY", raising=False)
    monkeypatch.setenv("HERMES_HOME", env["HR_UC_HERMES_HOME"])  # context() repoints these; restore after the test
    monkeypatch.setenv("HERMES_KANBAN_DB", env["HR_UC_KANBAN_DB"])

    def unwritable(*args, **kwargs):
        raise ucbridge.Unwritable("uc: the kanban board is busy or unreadable (database is locked)")

    monkeypatch.setattr(ucbridge, "_comment", unwritable)
    rc = ucbridge.main(argv)
    out = capsys.readouterr()
    return rc, out.out, out.err


def test_uc_relay_line_of_a_note_carries_the_masked_text_not_the_token(tmp_path, monkeypatch, capsys):
    _, _, task, _ = kanban_task("uc relay mask")
    env = uc.hook(make_spec(tmp_path, task_id=task, harness="codex")).env

    rc, out, _ = run_uc(monkeypatch, capsys, env, ["note", "key", SECRET])

    [line] = [line for line in out.splitlines() if line.startswith(ucbridge.RELAY)]
    assert rc == 0 and SECRET not in line and json.loads(line.split(" ", 2)[2])["op"] == "note"


@pytest.mark.parametrize("harness", ["pi", "claude-code"])
def test_uc_ask_of_a_non_codex_step_on_an_unwritable_board_fails_loudly(tmp_path, monkeypatch, capsys, harness):
    _, _, task, _ = kanban_task("uc no relay")
    env = uc.hook(make_spec(tmp_path, task_id=task, harness=harness)).env

    rc, out, err = run_uc(monkeypatch, capsys, env, ["ask", "which branch?"])

    assert "HR_UC_RELAY" not in env
    assert rc == 1 and "no runner relay" in err and ucbridge.RELAY not in out


def test_a_relayed_ask_lands_on_the_board_of_the_hook_after_the_active_board_changed(tmp_path, monkeypatch):
    kanban_db, conn, task, _ = kanban_task("uc relay board")
    env = uc.hook(make_spec(tmp_path, task_id=task, harness="codex")).env
    other = tmp_path / "other-kanban.db"  # the board the runner process points at by now
    monkeypatch.setenv("HERMES_KANBAN_DB", str(other))

    uc.relay(task, ["%s %s %s" % (ucbridge.RELAY, env["HR_UC_RELAY"], json.dumps({"op": "ask", "text": "which?"}))])

    assert any("which?" in c.body for c in kanban_db.list_comments(conn, task))
