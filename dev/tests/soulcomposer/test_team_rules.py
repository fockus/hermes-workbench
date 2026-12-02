"""Team rules of SC-CLI (I-039 a, b): a member without ``host`` is refused, an explicit empty team builds nothing
while a missing team.yaml builds every recipe, and ``team.mismatches`` reports descriptions without writing."""

from __future__ import annotations

import logging
import socket

import pytest
import yaml
from sc_fakes import install_store, profile

LEAD = {"profile": "default", "role": "lead", "zone": "planning", "host": "mac", "bricks": ["identity"]}
CODER = {"profile": "coder", "role": "coder", "zone": "code", "host": "mac", "reports_to": "default",
         "bricks": ["identity", "coder", "working"]}


@pytest.fixture
def store(sc_home, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "MAC.local")
    return install_store(sc_home)


def _team(store, text):
    (store / "team.yaml").write_text(text, encoding="utf-8")


def _files(sc_home):
    """(bytes, mtime) of every SOUL.md, profile.yaml and .cache file under the temp ~/.hermes."""
    keep = [p for p in sorted(sc_home.rglob("*")) if p.is_file()
            and (p.name in ("SOUL.md", "profile.yaml") or ".cache" in p.parts)]
    return {str(p): (p.read_bytes(), p.stat().st_mtime_ns) for p in keep}


@pytest.mark.parametrize("host", ["absent", None, "  "])
def test_a_member_without_host_is_refused_naming_it(sc_home, store, host):
    from soulcomposer import team

    (sc_home / "profiles" / "coder" / "profile.yaml").write_text("description: ''\n", encoding="utf-8")
    team.build(sc_home)  # a good team first: SOUL.md files, profile.yaml and the .cache record exist
    coder = {k: v for k, v in CODER.items() if k != "host"}
    if host != "absent":
        coder["host"] = host
    _team(store, yaml.safe_dump({"members": [LEAD, coder]}, sort_keys=False))
    (store / "bricks" / "identity.md").write_text("# Identity\nYou are a moved assistant.\n", encoding="utf-8")
    before = _files(sc_home)
    assert any(".cache" in name for name in before) and any(name.endswith("SOUL.md") for name in before)

    with pytest.raises(team.TeamError, match="team member coder has no host"):
        team.build(sc_home)

    assert _files(sc_home) == before


@pytest.mark.parametrize("text", ["members: []\n", "members:\n", "other: 1\n"])
def test_an_empty_members_list_builds_nothing(sc_home, store, caplog, text):
    from soulcomposer import team

    _team(store, text)  # recipes/default.yaml and recipes/coder.yaml stay

    with caplog.at_level(logging.WARNING, logger="soulcomposer"):
        out = team.build(sc_home)

    assert out.results == []
    assert not (sc_home / "SOUL.md").exists() and not (sc_home / "profiles" / "coder" / "SOUL.md").exists()
    assert [r.getMessage() for r in caplog.records].count(
        "soul-composer: team.yaml lists no members; nothing built") == 1


def test_a_missing_team_yaml_builds_every_recipe(sc_home, store):
    from soulcomposer import team

    (store / "team.yaml").unlink()
    (store / "recipes" / "default.yaml").write_text("bricks: [identity]\n", encoding="utf-8")

    out = team.build(sc_home)

    assert {r.bot: r.status for r in out.results} == {"default": "written", "coder": "written"}


def test_mismatches_reports_a_hand_written_description_without_writing(sc_home, store):
    from soulcomposer import bricks, team

    profile(sc_home, "tester")
    hand = sc_home / "profiles" / "coder" / "profile.yaml"
    hand.write_text("display_name: Coder\ndescription: Writes code by hand-picked rules\n", encoding="utf-8")
    empty = sc_home / "profiles" / "tester" / "profile.yaml"
    empty.write_text("description: ''\n", encoding="utf-8")
    tester = dict(CODER, profile="tester", role="tester", zone="tests")
    _team(store, yaml.safe_dump({"members": [LEAD, CODER, tester]}, sort_keys=False))
    before = _files(sc_home)
    loaded = bricks.load(store)

    found = team.mismatches(loaded, sc_home, team.local_members(loaded))

    assert [(m.profile, m.description, m.role) for m in found] == [("coder", "Writes code by hand-picked rules",
                                                                     "coder")]
    assert _files(sc_home) == before
    assert not (store / ".cache").exists()


@pytest.mark.parametrize("value", ["{}", "false", "0", "''"])
def test_a_members_value_that_is_not_a_list_is_refused(sc_home, store, value):
    from soulcomposer import bricks

    _team(store, "members: %s\n" % value)

    with pytest.raises(bricks.StoreError, match="members is not a list"):
        bricks.load(store)
