"""Scenarios 3, 4 and 5 of requirements.md over the real wiring (Task 11): plugins supply bricks with one writer
(REQ-005/015), the Team block with hierarchy and peers (REQ-006..009), and a new bot, doctor and migration
(REQ-010..013). Providers are synthetic plugins of the manager; ``hermes`` is the fake script on PATH."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml
from sc_int_world import HEADER, World, calls, fake_hermes, member, stamp

IMPORT = Path(__file__).parents[1] / "fixtures" / "import"


@pytest.fixture
def world(sc_home):
    return World(sc_home)


def test_REQ_005__plugins_supply_bricks_one_writer(world, caplog):
    # GIVEN the memory-bank and subagents plugins enabled and an llm-wiki provider with a cached render
    world.brick("identity", "# Identity\nYou are a provider-world assistant.\n")
    world.recipe("default", ["identity", "provider:memory-bank", "provider:subagents", "provider:llm-wiki"])
    world.provider("memory-bank", lambda: "<!-- mb-rules:start -->\n- Rule one.\n<!-- mb-rules:end -->")
    world.provider("subagents", lambda: "<!-- orchestrator:start -->\nDelegate.\n<!-- orchestrator:end -->")
    wiki = world.provider("llm-wiki", lambda: "## Wiki\nThe wiki index of the last good render.")
    world.start()

    # WHEN llm-wiki raises on render and a session starts after a brick change
    def broken():
        raise RuntimeError("wiki offline")

    wiki.render_soul_brick = broken
    world.brick("identity", "# Identity\nYou are a changed provider-world assistant.\n")
    with caplog.at_level(logging.WARNING, logger="soulcomposer"):
        world.start()

    # THEN the composer header is the first physical line and the provider blocks are in SOUL.md
    first = world.soul().read_bytes().split(b"\n", 1)[0].decode()
    assert HEADER.match(first), first
    text = world.text()
    assert "- Rule one." in text and "Delegate." in text and "changed provider-world" in text
    # AND the llm-wiki brick is its cached render, with a warning naming the provider
    assert "The wiki index of the last good render." in text
    assert any("llm-wiki failed to render" in r.getMessage() and "cached render" in r.getMessage()
               for r in caplog.records), [r.getMessage() for r in caplog.records]


def _team_world(world):
    for name in ("tester", "researcher"):
        world.profile(name)
    world.brick("identity", "# Identity\nYou are on a team.\n")
    world.team([member("default", "lead", "planning", ["identity", "team"]),
                member("coder", "coder", "code", ["identity", "team"], reports_to="default"),
                member("tester", "tester", "tests", ["identity", "team"], reports_to="default"),
                member("researcher", "researcher", "research", ["identity", "team"])])
    from hermes_cli.profiles import write_profile_meta

    write_profile_meta(world.root / "profiles" / "coder", description="writes code by hand", description_auto=False)


def test_REQ_006__team_block_hierarchy_and_peers(world):
    # GIVEN lead default, coder and tester reporting to it, a peer researcher, coder's description by hand
    _team_world(world)

    # WHEN the team is built
    rc, out = world.run("build")
    assert rc == 0, out

    # THEN each Team block names role, lead, reports, peers, every zone and the hand-off command
    lead, coder = world.text(), world.text("coder")
    assert "You are default, role: lead, zone: planning." in lead and "Lead: none" in lead
    assert "Reports: coder, tester" in lead and "Peers: researcher" in lead
    assert "Lead: default" in coder and "Peers: tester, researcher" in coder and "Reports: none" in coder
    for zone in ("planning", "code", "tests", "research"):
        assert "zone: %s" % zone in coder
    assert "hand off: message_agent to tester" in coder
    # AND tester's description becomes its role, coder's stays as written and doctor shows the mismatch
    from hermes_cli.profiles import read_profile_meta

    assert read_profile_meta(world.root / "profiles" / "tester")["description"] == "tester"
    assert read_profile_meta(world.root / "profiles" / "coder")["description"] == "writes code by hand"
    assert "coder: profile.yaml description 'writes code by hand' differs from its role 'coder'" in world.run(
        "doctor")[1]

    # WHEN team.yaml gets default reporting to coder: the cycle refuses the build and writes nothing
    team = yaml.safe_load((world.store / "team.yaml").read_text(encoding="utf-8"))["members"]
    team[0]["reports_to"] = "coder"
    world.team(team)
    before = [stamp(world.soul(b)) for b in ("default", "coder", "tester", "researcher")]
    rc, out = world.run("build")
    assert rc == 1 and "reports_to cycle" in out, out
    assert [stamp(world.soul(b)) for b in ("default", "coder", "tester", "researcher")] == before


def test_REQ_010__new_bot_doctor_and_migration(world, tmp_path, monkeypatch):
    # GIVEN the 18.6 KB main SOUL.md, a profile kanban-accept outside team.yaml, a member on host vps
    log = fake_hermes(tmp_path, monkeypatch)
    original = (IMPORT / "SOUL.md").read_bytes()
    world.soul().write_bytes(original)
    for name in ("memory-bank", "subagents"):
        world.provider(name, lambda name=name: (IMPORT / ("%s.md" % name)).read_text(encoding="utf-8"))
    world.profile("kanban-accept")
    world.team([member("scout", "scout", "remote", ["identity"], host="vps")])
    world.brick("identity", "# Identity\nA scout.\n")

    # WHEN hermes soul import: the build of the split matches the old text, the duplicate is reported, a backup kept
    rc, out = world.run("import")
    assert rc == 0, out
    assert "duplicated paragraph" in out
    assert world.soul().with_name("SOUL.md.bak").read_bytes() == original
    header, _, body = world.text().partition("\n")
    assert HEADER.match(header) and "".join(body.split()) == "".join(original.decode().split())

    # WHEN hermes soul new reviewer --role reviewer: a cloned profile, a team member, its SOUL built
    rc, out = world.run("new", "reviewer", "--role", "reviewer")
    assert rc == 0, out
    assert calls(log) == [["profile", "create", "reviewer", "--clone-from", "default"]]
    team = yaml.safe_load((world.store / "team.yaml").read_text(encoding="utf-8"))["members"]
    assert {"profile": "reviewer", "role": "reviewer"}.items() <= next(m for m in team
                                                                     if m["profile"] == "reviewer").items()
    assert HEADER.match(world.text("reviewer").splitlines()[0])

    # THEN doctor names kanban-accept (not in team.yaml) and vps (not in bot_peers)
    out = world.run("doctor")[1]
    assert "kanban-accept: profile is not in team.yaml" in out, out
    assert "vps: host of scout is missing from bot_peers in config.yaml" in out, out

    # AND a session start in the main profile rebuilds every local member after a brick edit
    brick = world.store / "bricks" / "main-0.md"
    brick.write_text(brick.read_text(encoding="utf-8") + "An edit after the import.\n", encoding="utf-8")
    world.start()
    assert all("An edit after the import." in world.text(b) for b in ("default", "reviewer"))
    assert not (world.root / "profiles" / "scout").exists()
