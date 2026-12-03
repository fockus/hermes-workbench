"""hermes-subagents end to end, phase 2 scenarios (spec Task 16; requirements.md Scenarios 8 and 9) through the stock
loader: team mode on the stock board with its own lifecycle hooks, and the shared agent API with a harness agent.
External boundaries only: stock delegate_task's deliveries and children (recorded), harness-runner (a fake package)."""

import pytest
from sa_e2e_host import Host, install
from sa_phase1 import Parent, write_agent
from sa_phase2_world import CREW, MAIN, BackgroundStock, HarnessRecorder, TeamWorld, card


def test_REQ_023__team_mode(sa_home, monkeypatch):
    install(sa_home.hermes)
    w = TeamWorld(lambda: Host(monkeypatch), monkeypatch)
    team = w.team
    team_id = team.create_team(MAIN, list(CREW), [
        card("A", files=["src/x.py"]), card("B", files=["src/x.py"]), card("C", deps=["A"]),
        card("D", deps=["B"]), card("E", verify="false"), card("F")])

    got = {n: team.claim_next(team_id, n) for n in CREW}
    by_title = {w.title(t): (n, t) for n, t in got.items()}
    assert set(by_title) == {"A", "E", "F"}  # unblocked cards only, never both same-file cards

    bob, e_id = by_title["E"]
    assert w.complete(e_id) == "ready" and w.told(bob)  # failing verification: reopened, the teammate told
    assert team.claim_next(team_id, bob) == e_id
    assert w.complete(e_id) == "blocked" and w.card(e_id).block_kind == "needs_input"

    ann, a_id = by_title["A"]
    assert w.complete(a_id) == "review"  # verified: waits for the lead
    assert w.complete(a_id) == "done"  # the lead approves
    cid, f_id = by_title["F"]
    assert w.complete(f_id) == "review"
    team.request_changes(team_id, f_id, "rename the helper")
    assert any("rename the helper" in m for m in w.told(cid))

    nxt = team.claim_next(team_id, ann)
    before = len(w.told(ann))
    w.stop(ann)
    w.stop(ann)
    assert len(w.told(ann)) == before + 1  # nudged once
    assert w.timeout(nxt) == "ready"  # back on the board after the claim timeout (stock rule)

    with pytest.raises(team.TeamRefused):
        team.create_team(w.kids["cid"].session, list(CREW), [card("Z")])
    assert w.h.tool("delegate_task", {"tasks": [{"goal": "sub-job"}]}, w.kids["cid"].session).action != "block"
    assert w.command("status").startswith("[team %s] 6 tasks" % team_id)
    assert "[team %s]" % team_id in w.h.turn(MAIN, "how is the team doing?")


def test_REQ_031__shared_agent_layer_and_harness_agents(sa_home, monkeypatch):
    from agent.subagent_lifecycle import bind_subagent_parent

    write_agent(sa_home.hermes / "agents", "codexer", "CODEX", model="codex:gpt-5.6-sol")
    install(sa_home.hermes)
    h = Host(monkeypatch)
    stock, harness = BackgroundStock(h, monkeypatch), HarnessRecorder(monkeypatch)
    from subagents.api import SubagentsAPI
    from subagents.limiter import get_limiter

    workflows, ultracode = SubagentsAPI(), SubagentsAPI()
    with bind_subagent_parent(Parent(MAIN)):
        runs = [workflows.spawn("general-purpose", "wf %d" % n, background=True, root_task="wf") for n in range(5)]
        runs += [ultracode.spawn("general-purpose", "uc %d" % n, background=True, root_task="uc") for n in range(3)]
        codex = workflows.spawn("codexer", "port the parser", root_task="wf")

    assert workflows.limiter() is ultracode.limiter() is get_limiter()
    assert len(workflows.status()) == 9 and (len(workflows.status("wf")), len(ultracode.status("uc"))) == (6, 3)
    states = [r.status for r in runs]
    assert states.count("running") == len(stock.spawned) == get_limiter().per_provider
    assert states.count("running") + states.count("queued") == 8
    assert codex.status == "done" and [s.model for s in harness.steps] == ["gpt-5.6-sol"]
    assert all("port the parser" not in t["goal"] for t in stock.spawned)
