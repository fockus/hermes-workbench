"""kanban-heartbeat Task 4: nudge and continue of harness and subagent runs from the cron tick (messengers.py).

The tick is its own short process: it delivers only what reaches a run without starting a model or a harness step
there (a harness step of this process; never a teammate, who runs in another process); anything else is the human question naming why.
Boards are stock ``kanban_db`` on a temporary HERMES_HOME with a frozen clock."""

import sys
from types import SimpleNamespace

import pytest
from kh_contract_board import Board, kb
from kh_contract_harness import model_modules
from kh_fakes import _journal, _run_tick, forget_model_clients

MIN = 60
TEAM, MATE, LEAD = "team-0a1b2c", "alice", "root-lead"


def _executor(**factories):
    from heartbeat import act, messengers, questions

    return act.Executor(messenger=messengers.Messengers(**factories), ask=questions.ask)


class RecordingRunner:
    def __init__(self):
        self.sent = []

    def send(self, task_id, text, mode):
        self.sent.append((task_id, text, mode))


def _harness_of(runner):
    return lambda: SimpleNamespace(runner_for=lambda task_id: runner)


def _stalled(board, assignee="ultracode-codex", claimer=None, created_by=None):
    task_id = kb().create_task(board.conn, title="stalled %s" % assignee, assignee=assignee, created_by=created_by)
    assert kb().claim_task(board.conn, task_id, ttl_seconds=6 * 3600, claimer=claimer) is not None
    return task_id


def _reason(env, task_id):
    (row,) = [r for r in _journal(env) if r[0] == task_id]
    return row[1], row[2]


def test_harness_nudge_steers_the_step_running_in_this_process(hb_env):
    board, runner = Board(hb_env), RecordingRunner()
    task_id = _stalled(board)
    hb_env.clock.advance(31 * MIN)

    _run_tick(hb_env, executor=_executor(harness=_harness_of(runner)))

    ((sent_id, text, mode),) = runner.sent
    assert (sent_id, mode) == (task_id, "steer") and text.startswith("[heartbeat] nudge — ")
    assert board.hb_comments(task_id)[0].startswith("[heartbeat] nudge — ")
    assert _reason(hb_env, task_id)[0] == "nudge" and board.task(task_id).status == "running"


def test_harness_nudge_reaches_a_real_runner_step_without_resume_or_model(hb_env, monkeypatch):
    from harnessrunner import live, runner as runners

    board = Board(hb_env)
    task_id = _stalled(board)
    hb_env.clock.advance(31 * MIN)
    real, step = runners.Runner(), live.Live()
    real._active[task_id] = step  # the step runs in this process; no CLI is started
    resumed = []
    monkeypatch.setattr(runners.Runner, "resume", lambda self, tid: resumed.append(tid))
    forget_model_clients(monkeypatch)

    _run_tick(hb_env, executor=_executor())

    assert len(step.queued) == 1 and step.queued[0].startswith("[heartbeat] nudge — ")
    assert _reason(hb_env, task_id)[0] == "nudge"
    assert resumed == [] and model_modules() == []


def test_harness_step_of_another_process_becomes_one_question(hb_env):
    board = Board(hb_env)
    task_id = _stalled(board)
    hb_env.clock.advance(31 * MIN)

    _run_tick(hb_env, executor=_executor())

    action, reason = _reason(hb_env, task_id)
    assert action == "ask_human" and "does not run in this process" in reason and "nudge not taken" in reason
    assert board.asked(task_id)


def test_harness_continue_queues_the_continue_note():
    from heartbeat import messengers

    runner = RecordingRunner()
    task = SimpleNamespace(id="t1", assignee="ultracode-codex", claim_lock=None, created_by=None)

    assert messengers.Messengers(harness=_harness_of(runner)).continue_(task) is True
    assert runner.sent == [("t1", "[heartbeat] continue", "queue")]


class Names:
    def __init__(self, state):
        self.state = state

    def root_of(self, session):
        return session

    def sole_root(self):
        return ""

    def resolve(self, name, root):
        from subagents.names import NamedAgent

        return NamedAgent(name, "sa-1", root, self.state, root) if (name, root) == (MATE, LEAD) else None


class AgentMessenger:
    """Replaces subagents.messages.Messenger inside a real SubagentsAPI."""

    def __init__(self, state="running", reply=None):
        self.names, self.reply, self.calls = Names(state), reply or {"delivered": True}, []

    def deliver(self, to, text, sender, session):
        self.calls.append((to, text, sender, session))
        return self.reply


def _team_api(messenger):
    def build():
        from subagents.api import SubagentsAPI

        return SubagentsAPI(messenger=messenger)
    return build


def test_team_nudge_to_a_live_teammate_is_never_sent_from_the_tick(hb_env, monkeypatch):
    # stock steers only children of this process, and send re-reads the state: a teammate that stops in between
    # would get a stock continue, a model run inside the cron tick (NFR-001), so the tick never calls send
    board, agents = Board(hb_env), AgentMessenger()
    task_id = _stalled(board, TEAM, "%s:%s" % (TEAM, MATE), LEAD)
    hb_env.clock.advance(31 * MIN)
    forget_model_clients(monkeypatch)

    _run_tick(hb_env, executor=_executor(subagents=_team_api(agents)))

    action, reason = _reason(hb_env, task_id)
    assert agents.calls == [] and action == "ask_human" and board.asked(task_id)
    assert "teammate alice runs in another process" in reason and "nudge not taken" in reason
    assert model_modules() == []


@pytest.mark.parametrize("claimer, agents, why", [
    (None, AgentMessenger(), "no teammate holds"),
    ("%s:%s" % (TEAM, MATE), AgentMessenger(state="completed"), "is not running"),
    ("%s:bob" % TEAM, AgentMessenger(), "no named agent bob"),
])
def test_team_nudge_that_cannot_be_steered_becomes_the_question(hb_env, claimer, agents, why):
    board = Board(hb_env)
    task_id = _stalled(board, TEAM, claimer, LEAD)
    hb_env.clock.advance(31 * MIN)

    _run_tick(hb_env, executor=_executor(subagents=_team_api(agents)))

    action, reason = _reason(hb_env, task_id)
    assert action == "ask_human" and why in reason and board.asked(task_id)
    assert agents.calls == []


@pytest.mark.parametrize("module, assignee, why", [
    ("harnessrunner.runner", "ultracode-codex", "harness-runner is not installed"),
    ("subagents.api", TEAM, "hermes-subagents is not installed"),
])
def test_absent_plugin_becomes_a_question_and_the_tick_goes_on(hb_env, monkeypatch, module, assignee, why):
    board = Board(hb_env)
    run_id = _stalled(board, assignee, "%s:%s" % (TEAM, MATE) if assignee == TEAM else None, LEAD)
    profile_id = board.claimed("profile run")
    hb_env.clock.advance(31 * MIN)
    monkeypatch.setitem(sys.modules, module, None)

    _run_tick(hb_env, executor=_executor())

    action, reason = _reason(hb_env, run_id)
    assert action == "ask_human" and why in reason and board.asked(run_id)
    assert _reason(hb_env, profile_id)[0] == "nudge"


def test_default_executor_uses_the_messengers():
    from heartbeat import act, messengers, questions

    assert isinstance(act.DEFAULT.messenger, messengers.Messengers) and act.DEFAULT.ask is questions.ask


TOKEN = "sk-ant-api03-" + "Zq7Rk2Lm9Xw4" * 6


class RefusingRunner(RecordingRunner):
    def send(self, task_id, text, mode):
        raise ValueError("step %s: pi refused the steer: bad key %s" % (task_id, TOKEN))


def test_undelivered_reason_is_masked_in_the_comment_and_the_journal(hb_env):
    board = Board(hb_env)
    task_id = _stalled(board)
    hb_env.clock.advance(31 * MIN)

    _run_tick(hb_env, executor=_executor(harness=_harness_of(RefusingRunner())))

    action, reason = _reason(hb_env, task_id)
    assert action == "ask_human" and "pi refused the steer" in reason
    assert TOKEN not in reason and all(TOKEN not in c for c in board.hb_comments(task_id))


def test_harness_step_of_the_loader_copy_of_harness_runner_is_reached(hb_env, monkeypatch):
    # Hermes imports a directory plugin as hermes_plugins.<slug>: a Runner made by that copy is in its own _RUNNERS
    import importlib.util
    import types
    from pathlib import Path

    import harnessrunner

    board = Board(hb_env)
    task_id = _stalled(board)
    hb_env.clock.advance(31 * MIN)
    name = "hermes_plugins.harness_runner"
    if "hermes_plugins" not in sys.modules:
        monkeypatch.setitem(sys.modules, "hermes_plugins", types.ModuleType("hermes_plugins"))
    root = Path(harnessrunner.__file__).parent
    spec = importlib.util.spec_from_file_location(name, root / "__init__.py", submodule_search_locations=[str(root)])
    package = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, package)
    spec.loader.exec_module(package)
    copy = importlib.import_module(name + ".runner")
    live = importlib.import_module(name + ".live")
    try:
        real, step = copy.Runner(), live.Live()
        real._active[task_id] = step
        monkeypatch.setitem(sys.modules, "harnessrunner.runner", None)  # the source checkout is not on sys.path

        _run_tick(hb_env, executor=_executor())
    finally:
        for key in [key for key in sys.modules if key.startswith(name + ".")]:
            del sys.modules[key]

    assert len(step.queued) == 1 and step.queued[0].startswith("[heartbeat] nudge — ")
    assert _reason(hb_env, task_id)[0] == "nudge"


class BoardNames(Names):
    """Names as the subagents store keeps them: in the kanban.db of the board current at the read."""

    def __init__(self, state, slug):
        super().__init__(state)
        self.slug = slug

    def resolve(self, name, root):
        from hermes_cli.kanban_db import kanban_db_path

        return super().resolve(name, root) if kanban_db_path() == kanban_db_path(self.slug) else None


def test_team_card_on_a_second_board_is_looked_up_on_that_board(hb_env):
    other, agents = Board(hb_env, "other"), AgentMessenger()
    agents.names = BoardNames("running", "other")
    task_id = _stalled(other, TEAM, "%s:%s" % (TEAM, MATE), LEAD)
    hb_env.clock.advance(31 * MIN)

    _run_tick(hb_env, executor=_executor(subagents=_team_api(agents)))

    (row,) = [r for r in _journal(hb_env) if r[0] == task_id]
    assert row[1] == "ask_human" and "teammate alice runs in another process" in row[2], row
