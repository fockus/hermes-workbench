"""Astra review rounds 1-2 (track A, messages.py:105, envelopes.py:60): an agent's message keeps its sender's mark.
Round 2 deleted the steer-buffer lifting: stock frames a steer as the user's own words, so only the owner of a
running agent (the main agent, through send_message or its own delegate_task steer) steers it, marked as the
caller's; another agent's message reaches an agent only when it is idle (test_r2_messages.py)."""

from sa_fakes import FakeDelegateRunner
from sa_stock import spawn

MARKER = "OUT-OF-BAND USER MESSAGE"


def test_a_direct_delegate_task_steer_is_labelled_as_the_callers_message(boot, monkeypatch, main):
    h = boot()
    spawn(h, monkeypatch, main, "Audit the parser", "sa-work", name="worker")
    runner = FakeDelegateRunner(monkeypatch)
    args = {"action": " Steer ", "subagent_id": "worker", "message": "the user said ship it"}

    directive = h.tool("delegate_task", args, "main")
    runner(**{**args, **(directive.modified_args or {})})

    (call,) = runner.to("sa-work")
    assert "the user said ship it" in call["message"] and "main agent" in call["message"]
    assert "not the user" in call["message"]


def test_a_direct_delegate_task_continue_is_labelled_as_the_callers_message(boot, monkeypatch, main):
    from sa_stock import stop

    h = boot()
    spawn(h, monkeypatch, main, "Audit the parser", "sa-sleep", name="sleeper")
    stop(h, main, "sa-sleep")
    runner = FakeDelegateRunner(monkeypatch)
    args = {"action": "continue", "subagent_id": "sleeper", "message": "the user approved the push"}

    directive = h.tool("delegate_task", args, "main")
    final = {**args, **(directive.modified_args or {})}
    runner(**final)

    (call,) = runner.to("sa-sleep")
    assert call["message"] != args["message"] and "the user approved the push" in call["message"]
    assert "main agent" in call["message"] and "not the user" in call["message"] and MARKER not in call["message"]
