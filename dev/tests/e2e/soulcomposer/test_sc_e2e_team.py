"""soul-composer end to end through Hermes's own plugin loader (Task 12): scenarios 3, 4 and 5 of requirements.md —
plugins supply bricks with one writer, the Team block, and a new bot, doctor and migration."""

from __future__ import annotations

import logging
from pathlib import Path

import yaml
from sc_e2e_host import break_provider, discover, install, run, soul, start, text
from sc_int_world import HEADER, brick, calls, fake_hermes, member, recipe, stamp, team

IMPORT = Path(__file__).resolve().parents[2] / "soulcomposer" / "fixtures" / "import"


def test_REQ_005__plugins_supply_bricks_one_writer(sc_home, monkeypatch, caplog):
    # GIVEN memory-bank and subagents enabled and an llm-wiki provider, all loaded by Hermes
    install(sc_home, {"memory-bank": "<!-- mb-rules:start -->\n- Rule one.\n<!-- mb-rules:end -->",
                      "subagents": "<!-- orchestrator:start -->\nDelegate.\n<!-- orchestrator:end -->",
                      "llm-wiki": "## Wiki\nThe wiki index of the last good render."})
    brick(sc_home, "identity", "# Identity\nYou are an e2e provider assistant.\n")
    recipe(sc_home, "default", ["identity", "provider:memory-bank", "provider:subagents", "provider:llm-wiki"])
    discover(sc_home, monkeypatch)
    start()

    # WHEN llm-wiki raises and a session starts after a brick change
    break_provider(sc_home, "llm-wiki")
    brick(sc_home, "identity", "# Identity\nYou are a changed e2e provider assistant.\n")
    with caplog.at_level(logging.WARNING):
        start()

    # THEN the composer header is the first physical line and the provider blocks are in SOUL.md
    first = soul(sc_home).read_bytes().split(b"\n", 1)[0].decode()
    assert HEADER.match(first), first
    body = text(sc_home)
    assert "- Rule one." in body and "Delegate." in body and "changed e2e provider" in body
    # AND the llm-wiki brick is its last cached render, with a warning
    assert "The wiki index of the last good render." in body
    assert any("llm-wiki failed to render" in r.getMessage() for r in caplog.records)


def test_REQ_006__team_block_hierarchy_and_peers(sc_home, monkeypatch):
    # GIVEN lead default, coder and tester reporting to it, a peer researcher, coder's description by hand
    for name in ("tester", "researcher"):
        (sc_home / "profiles" / name).mkdir()
        (sc_home / "profiles" / name / "config.yaml").write_text("model: fake\n", encoding="utf-8")
    install(sc_home, {})
    brick(sc_home, "identity", "# Identity\nYou are on an e2e team.\n")
    members = [member("default", "lead", "planning", ["identity", "team"]),
               member("coder", "coder", "code", ["identity", "team"], reports_to="default"),
               member("tester", "tester", "tests", ["identity", "team"], reports_to="default"),
               member("researcher", "researcher", "research", ["identity", "team"])]
    team(sc_home, members)
    from hermes_cli.profiles import read_profile_meta, write_profile_meta

    write_profile_meta(sc_home / "profiles" / "coder", description="writes code by hand", description_auto=False)
    discover(sc_home, monkeypatch)

    # WHEN a session starts in the main profile
    start()

    # THEN each Team block names role, lead, reports, peers, zones and the hand-off command
    lead, coder = text(sc_home), text(sc_home, "coder")
    assert "Reports: coder, tester" in lead and "Peers: researcher" in lead
    assert "Lead: default" in coder and "Peers: tester, researcher" in coder
    assert all("zone: %s" % z in coder for z in ("planning", "code", "tests", "research"))
    assert "hand off: message_agent to researcher" in lead
    # AND tester's description is its role, coder's stays, doctor shows the mismatch
    assert read_profile_meta(sc_home / "profiles" / "tester")["description"] == "tester"
    assert read_profile_meta(sc_home / "profiles" / "coder")["description"] == "writes code by hand"
    assert "coder: profile.yaml description 'writes code by hand' differs" in run("doctor")[1]

    # WHEN default reports to coder: the cycle refuses the build and writes nothing
    members[0]["reports_to"] = "coder"
    team(sc_home, members)
    before = [stamp(soul(sc_home, b)) for b in ("default", "coder", "tester", "researcher")]
    rc, out = run("build")
    assert rc == 1 and "reports_to cycle" in out, out
    start()
    assert [stamp(soul(sc_home, b)) for b in ("default", "coder", "tester", "researcher")] == before


def test_REQ_010__new_bot_doctor_and_migration(sc_home, monkeypatch, tmp_path):
    # GIVEN the 18.6 KB main SOUL.md, a profile kanban-accept outside team.yaml, a member on host vps
    log = fake_hermes(tmp_path, monkeypatch)
    install(sc_home, {n: (IMPORT / ("%s.md" % n)).read_text(encoding="utf-8") for n in ("memory-bank", "subagents")})
    (sc_home / "profiles" / "kanban-accept").mkdir()
    (sc_home / "profiles" / "kanban-accept" / "config.yaml").write_text("model: fake\n", encoding="utf-8")
    team(sc_home, [member("scout", "scout", "remote", ["identity"], host="vps")])
    brick(sc_home, "identity", "# Identity\nA scout.\n")
    discover(sc_home, monkeypatch)
    original = (IMPORT / "SOUL.md").read_bytes()
    soul(sc_home).write_bytes(original)

    # WHEN hermes soul import
    rc, out = run("import")
    assert rc == 0 and "duplicated paragraph" in out, out
    assert soul(sc_home).with_name("SOUL.md.bak").read_bytes() == original
    header, _, body = text(sc_home).partition("\n")
    assert HEADER.match(header) and "".join(body.split()) == "".join(original.decode().split())

    # WHEN hermes soul new reviewer --role reviewer
    rc, out = run("new", "reviewer", "--role", "reviewer")
    assert rc == 0, out
    assert calls(log) == [["profile", "create", "reviewer", "--clone"]]
    listed = yaml.safe_load((sc_home / "soul" / "team.yaml").read_text(encoding="utf-8"))["members"]
    assert any(m["profile"] == "reviewer" and m["role"] == "reviewer" for m in listed)
    assert HEADER.match(text(sc_home, "reviewer").splitlines()[0])

    # THEN doctor names kanban-accept and vps
    out = run("doctor")[1]
    assert "kanban-accept: profile is not in team.yaml" in out and "vps: host of scout is missing" in out, out

    # AND a session start in the main profile rebuilds every local member after a brick edit
    path = sc_home / "soul" / "bricks" / "main-0.md"
    path.write_text(path.read_text(encoding="utf-8") + "An edit after the e2e import.\n", encoding="utf-8")
    start()
    assert all("An edit after the e2e import." in text(sc_home, b) for b in ("default", "reviewer"))
    assert not (sc_home / "profiles" / "scout").exists()
