"""Phase 2 integration (spec Task 15): requirements.md Scenario 8 (team mode) and Scenario 9 (shared agent layer and
harness agents) over the real wiring: subagents.register into a real PluginContext of a fresh PluginManager, stock
kanban_db in a temporary HERMES_HOME firing its own lifecycle hooks, stock directives and routes. External boundaries
only: stock delegate_task's deliveries and children, and harness-runner."""

import pytest
from sa_phase1 import Parent, write_agent
from sa_phase2_world import CREW, MAIN, BackgroundStock, HarnessRecorder, TeamWorld, card


@pytest.fixture
def world(boot, monkeypatch, tmp_path):
    (tmp_path / "project" / ".memory-bank").mkdir(parents=True, exist_ok=True)
    return TeamWorld(boot, monkeypatch)


def test_REQ_023__team_mode(world):
    w, team = world, world.team
    # GIVEN a team of three on a board with six tasks: two depend on others, two touch the same file
    team_id = team.create_team(MAIN, list(CREW), [
        card("A", files=["src/x.py"]), card("B", files=["src/x.py"]), card("C", deps=["A"]),
        card("D", deps=["B"]), card("E", verify="false"), card("F")])
    board = w.command("status")
    assert all("] %s (" % t in board for t in "ABCDEF")

    # THEN teammates self-claim unblocked tasks, the same-file tasks never at once
    got = {n: team.claim_next(team_id, n) for n in CREW}
    claimed = {w.title(t) for t in got.values()}
    assert claimed == {"A", "E", "F"} and not {"C", "D"} & claimed
    by_title = {w.title(t): (n, t) for n, t in got.items()}

    # a task done with failing verification is reopened and its teammate told; twice failed -> blocked needs_input
    bob, e_id = by_title["E"]
    assert w.complete(e_id) == "ready" and w.told(bob)
    assert team.claim_next(team_id, bob) == e_id
    assert w.complete(e_id) == "blocked" and w.card(e_id).block_kind == "needs_input"

    # a passing task waits in Review until the lead approves; then the dependent and the same-file task are free
    ann, a_id = by_title["A"]
    assert w.complete(a_id) == "review"
    assert w.complete(a_id) == "done"  # the lead approves: stock completes the card from Review
    nxt = team.claim_next(team_id, ann)
    assert w.title(nxt) in ("B", "C")

    # the lead requests changes on another passing task: reopened, the feedback sent to its teammate
    cid, f_id = by_title["F"]
    assert w.complete(f_id) == "review"
    team.request_changes(team_id, f_id, "rename the helper")
    assert w.card(f_id).status in ("ready", "todo", "running")
    assert any("rename the helper" in m for m in w.told(cid))

    # the idle teammate is nudged once, its task back on the board after the claim timeout (stock rule)
    before = len(w.told(ann))
    w.stop(ann)
    w.stop(ann)
    assert len(w.told(ann)) == before + 1 and "still assigned to you" in w.told(ann)[-1]
    assert w.timeout(nxt) == "ready"

    # a nested team is refused while the teammate's own subagents work
    with pytest.raises(team.TeamRefused):
        team.create_team(w.kids["cid"].session, ["ann", "bob", "cid"], [card("Z")])
    assert w.h.tool("delegate_task", {"tasks": [{"goal": "sub-job"}]}, w.kids["cid"].session).action != "block"

    # /team status shows the board kanban-gantt shows (the lane), and the session card carries the same progress
    board = w.command("status")
    assert board.startswith("[team %s] 6 tasks" % team_id) and "] E (%s)" % e_id in board
    assert "[team %s]" % team_id in w.h.turn(MAIN, "how is the team doing?")


def test_REQ_031__shared_agent_layer_and_harness_agents(boot, isolated_home, monkeypatch):
    from agent.subagent_lifecycle import bind_subagent_parent

    # GIVEN workflow-engine and ultracode on the plugin API, and a codex agent on a host with harness-runner
    write_agent(isolated_home / "agents", "codexer", "CODEX", model="codex:gpt-5.6-sol")
    h = boot()
    stock, harness = BackgroundStock(h, monkeypatch), HarnessRecorder(monkeypatch)
    from subagents.api import SubagentsAPI
    from subagents.limiter import get_limiter

    workflows, ultracode = SubagentsAPI(), SubagentsAPI()
    # WHEN a workflow spawns five agents and ultracode three while the codex agent is requested
    with bind_subagent_parent(Parent(MAIN)):
        runs = [workflows.spawn("general-purpose", "wf step %d" % n, background=True, root_task="wf") for n in range(5)]
        runs += [ultracode.spawn("general-purpose", "uc step %d" % n, background=True, root_task="uc")
                 for n in range(3)]
        codex = workflows.spawn("codexer", "port the parser", root_task="wf")

    # THEN all of them go through one limiter and one status
    assert workflows.limiter() is ultracode.limiter() is get_limiter()
    assert len(workflows.status()) == len(ultracode.status()) == 9
    assert (len(workflows.status("wf")), len(ultracode.status("uc"))) == (6, 3)
    states = [r.status for r in runs]
    running = states.count("running")
    assert running == len(stock.spawned) and running + states.count("queued") == 8
    assert running == get_limiter().per_provider  # every routed child counts on its provider in the one limiter
    # AND the codex-prefixed agent runs in the harness, never in delegate_task
    assert codex.status == "done" and [s.model for s in harness.steps] == ["gpt-5.6-sol"]
    assert all("port the parser" not in t["goal"] for t in stock.spawned)
