"""A script's terminal call keeps stock's dangerous-command approval (AGR-026: terminal is in the SDK
under stock approvals). Real AIAgent turn with a mocked model client, the real terminal tool on the
local backend, and the CLI approval callback the user's prompt would answer."""

import json
import shlex

import pytest
from cm_stock import StockHermes, agent_turn, model_call, tool_results


@pytest.fixture
def hermes(monty, monkeypatch, tmp_path):
    import tools.approval as approval
    from tools import approval_context
    from tools.terminal_tool import set_approval_callback

    monkeypatch.chdir(tmp_path)
    for key in ("HERMES_EXEC_ASK", "HERMES_GATEWAY_SESSION", "HERMES_SESSION_PLATFORM", "HERMES_CRON_SESSION",
                "HERMES_YOLO_MODE"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("HERMES_INTERACTIVE", "1")  # an interactive CLI session: a human answers
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval_context, "_get_approval_mode", lambda: "manual")
    monkeypatch.setattr(approval, "_session_approved", {})
    monkeypatch.setattr(approval, "_permanent_approved", set())
    monkeypatch.setattr(approval, "_denial_tally", {})
    stock = StockHermes(monkeypatch, "codemode")
    yield stock
    set_approval_callback(None)
    stock.close()


def _folders(tmp_path, *names):
    folders = [tmp_path / name for name in names]
    for folder in folders:
        folder.mkdir()
        assert folder.resolve().parent == tmp_path.resolve()  # the only folders this test may delete
    return folders, ["rm -rf %s" % shlex.quote(str(folder)) for folder in folders]


def test_a_nested_dangerous_command_runs_once_approved_and_a_refusal_stops_the_script(hermes, tmp_path):
    from tools.terminal_tool import set_approval_callback

    (approved, denied, later), (allow, deny, after) = _folders(tmp_path, "remove-me", "keep-me", "keep-me-too")
    asked = []

    def user(command, description, **kw):
        asked.append(command)
        return "once" if command != deny else "deny"  # approve every command but one

    set_approval_callback(user)  # the calling agent's thread, as the CLI registers it
    code = ("out = []\nfor c in %r:\n    try:\n        await tools.terminal(command=c)\n"
            "        out.append('ran')\n    except Exception as e:\n        out.append('refused')\nout"
            % [allow, deny, after])

    _, turn = agent_turn(tmp_path / "agent-home", ["terminal", "codemode"],
                         [[model_call("call-code", "codemode", {"code": code})]])
    result = json.loads(tool_results(turn)[-1])

    assert asked == [allow, deny]  # AGR-048: the user's no stops the script; the third is never asked
    assert not approved.exists() and denied.exists() and later.exists()
    assert result["result_json"] is None
    assert "the user refused tools.terminal" in result["error"] and "ask the user" in result["error"]


def test_a_refusal_inside_a_gather_starts_none_of_the_calls_after_it(hermes, tmp_path):
    from tools.terminal_tool import set_approval_callback

    (denied, later), (deny, after) = _folders(tmp_path, "keep-me", "keep-me-too")
    asked = []

    def user(command, description, **kw):
        asked.append(command)
        return "deny" if command == deny else "once"

    set_approval_callback(user)
    code = "import asyncio\nawait asyncio.gather(tools.terminal(command=%r), tools.terminal(command=%r))" % (deny, after)

    _, turn = agent_turn(tmp_path / "agent-home", ["terminal", "codemode"],
                         [[model_call("call-code", "codemode", {"code": code})]])
    result = json.loads(tool_results(turn)[-1])

    assert asked == [deny]
    assert denied.exists() and later.exists()
    assert "the user refused tools.terminal" in result["error"] and "not run (2)" in result["error"]
