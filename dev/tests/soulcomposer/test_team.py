"""Team model and Team block (Task 6: REQ-006, 007, 008, 009, 019): a team of the main bot ``default`` (lead),
coder and tester (its reports), researcher (a peer) and the remote bot scout on host vps, built on host mac."""

from __future__ import annotations

import socket

import pytest
import yaml
from sc_fakes import install_store, profile

ZONES = {"default": "planning", "coder": "code", "tester": "tests", "researcher": "research", "scout": "servers"}
ROLES = {"default": "lead", "coder": "coder", "tester": "tester", "researcher": "researcher", "scout": "scout"}


def _member(name, reports_to=None, host="mac"):
    out = {"profile": name, "role": ROLES[name], "zone": ZONES[name], "host": host, "bricks": ["identity", "team"]}
    if reports_to:
        out["reports_to"] = reports_to
    return out


MEMBERS = [_member("default"), _member("coder", "default"), _member("tester", "default"), _member("researcher"),
           _member("scout", "default", host="vps")]


@pytest.fixture
def store(sc_home, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "MAC.local")
    root = install_store(sc_home)
    (root / "recipes" / "coder.yaml").unlink()
    _team(root, MEMBERS)
    for name in ("tester", "researcher", "outsider", "scout"):  # scout's folder exists here but lives on vps
        profile(sc_home, name)
    (root / "recipes" / "outsider.yaml").write_text("bricks: [identity]\n", encoding="utf-8")
    return root


def _team(root, members):
    (root / "team.yaml").write_text(yaml.safe_dump({"members": members}, sort_keys=False), encoding="utf-8")


def _build(sc_home, host=None):
    from soulcomposer import team

    return team.build(sc_home, host=host)


def _home(sc_home, bot):
    return sc_home if bot == "default" else sc_home / "profiles" / bot


def _soul(sc_home, bot):
    path = _home(sc_home, bot) / "SOUL.md"
    return path.read_text(encoding="utf-8") if path.exists() else None


def _line(soul, start):
    return next(ln for ln in soul.splitlines() if ln.startswith(start))


def _snapshot(root):
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else None
            for p in sorted(root.rglob("*"))}


def _meta(sc_home, bot):
    path = _home(sc_home, bot) / "profile.yaml"
    return yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}


def test_each_team_block_names_lead_reports_peers_every_zone_and_the_handoff(sc_home, store):
    out = _build(sc_home)

    assert {r.bot: r.status for r in out.results} == dict.fromkeys(("default", "coder", "tester", "researcher"),
                                                                    "written")
    for bot in ("default", "coder", "tester", "researcher"):
        soul = _soul(sc_home, bot)
        assert "## Team" in soul and "role: %s" % ROLES[bot] in soul and "zone: %s" % ZONES[bot] in soul
        assert all(zone in soul for zone in ZONES.values()), bot
        assert "message_agent" in soul and "@vps/scout" in soul and "hermes peer dm vps/scout" in soul
    lead = _soul(sc_home, "default")
    assert _line(lead, "Lead:") == "Lead: none"
    assert _line(lead, "Reports:") == "Reports: coder, tester, @vps/scout"
    assert _line(lead, "Peers:") == "Peers: researcher"
    coder = _soul(sc_home, "coder")
    assert _line(coder, "Lead:") == "Lead: default"
    assert _line(coder, "Reports:") == "Reports: none"
    assert _line(coder, "Peers:") == "Peers: tester, researcher, @vps/scout"
    assert "- tester · role: tester · zone: tests · hand off: message_agent to tester" in coder
    assert "- @vps/scout · role: scout · zone: servers · hand off: hermes peer dm vps/scout" in coder
    assert _line(_soul(sc_home, "researcher"), "Peers:") == "Peers: default"


def test_moving_tester_under_coder_rewrites_coder_tester_and_their_old_lead_only(sc_home, store):
    _build(sc_home)
    before = {bot: _soul(sc_home, bot) for bot in ("default", "coder", "tester", "researcher")}
    _team(store, [_member("tester", "coder") if m["profile"] == "tester" else m for m in MEMBERS])

    out = _build(sc_home)

    changed = sorted(bot for bot in before if _soul(sc_home, bot) != before[bot])
    # default lists its reports, so losing tester changes it too; researcher's block does not involve either
    assert changed == ["coder", "default", "tester"]
    assert {r.bot: r.status for r in out.results}["researcher"] == "unchanged"
    assert _line(_soul(sc_home, "coder"), "Reports:") == "Reports: tester"
    assert _line(_soul(sc_home, "tester"), "Lead:") == "Lead: coder"
    assert _line(_soul(sc_home, "default"), "Reports:") == "Reports: coder, @vps/scout"


@pytest.mark.parametrize("links, names", [({"default": "coder"}, ["coder", "default"]),
                                          ({"coder": "ghost"}, ["coder", "ghost"]),
                                          ({"tester": "tester"}, ["tester"])])
def test_a_bad_reports_to_refuses_the_build_naming_the_members_and_changes_nothing(sc_home, store, links, names):
    from soulcomposer.team import TeamError

    _build(sc_home)
    _team(store, [dict(m, reports_to=links[m["profile"]]) if m["profile"] in links else m for m in MEMBERS])
    (store / "bricks" / "identity.md").write_text("# Identity\nYou are a moved assistant.\n", encoding="utf-8")
    (sc_home / "profiles" / "tester" / "profile.yaml").write_text("description: ''\n", encoding="utf-8")
    before = _snapshot(sc_home)

    with pytest.raises(TeamError) as refused:
        _build(sc_home)

    assert all(name in str(refused.value) for name in names), str(refused.value)
    assert _snapshot(sc_home) == before


@pytest.mark.parametrize("member", [{"profile": "coder", "zone": "code"}, {"profile": "coder", "role": "coder"},
                                    {"profile": "coder", "role": "coder", "zone": "code", "host": "Bad Host"}])
def test_a_member_without_role_zone_or_a_valid_host_is_refused(sc_home, store, member):
    from soulcomposer.team import TeamError

    _team(store, [MEMBERS[0], dict(member, bricks=["identity"])])

    with pytest.raises(TeamError, match="coder"):
        _build(sc_home)
    assert _soul(sc_home, "default") is None


def test_a_hand_written_description_stays_and_is_a_mismatch_while_empty_and_auto_ones_follow_the_role(sc_home, store):
    hand = "Writes code by hand-picked rules"
    (sc_home / "profiles" / "coder" / "profile.yaml").write_text(
        yaml.safe_dump({"description": hand, "description_auto": False}), encoding="utf-8")
    (sc_home / "profiles" / "researcher" / "profile.yaml").write_text(
        yaml.safe_dump({"description": "an LLM guess", "description_auto": True}), encoding="utf-8")
    (sc_home / "profile.yaml").write_text(yaml.safe_dump({"description": "lead"}), encoding="utf-8")
    lead_before = (sc_home / "profile.yaml").stat().st_mtime_ns

    out = _build(sc_home)

    assert _meta(sc_home, "coder")["description"] == hand
    assert [(m.profile, m.description, m.role) for m in out.mismatches] == [("coder", hand, "coder")]
    assert _meta(sc_home, "tester") == {"description": "tester", "description_auto": False}
    assert _meta(sc_home, "researcher") == {"description": "researcher", "description_auto": False}
    assert (sc_home / "profile.yaml").stat().st_mtime_ns == lead_before  # already the role: not rewritten
    assert not (sc_home / "profiles" / "scout" / "profile.yaml").exists()
    record = sc_home / "soul" / ".cache" / "descriptions.yaml"
    assert record.stat().st_mode & 0o777 == 0o600

    _team(store, [dict(m, role="qa") if m["profile"] == "tester" else m for m in MEMBERS])
    out = _build(sc_home)

    assert _meta(sc_home, "tester")["description"] == "qa"  # the composer's own text follows a role change
    assert _meta(sc_home, "coder")["description"] == hand
    assert [m.profile for m in out.mismatches] == ["coder"]


def test_only_members_of_this_machine_are_built(sc_home, store):
    out = _build(sc_home)

    assert sorted(r.bot for r in out.results) == ["coder", "default", "researcher", "tester"]
    assert _soul(sc_home, "scout") is None
    assert _soul(sc_home, "outsider") is None


def test_on_the_remote_host_only_its_bot_is_built_and_it_addresses_the_others_by_host(sc_home, store):
    out = _build(sc_home, host="vps")

    assert [r.bot for r in out.results] == ["scout"]
    scout = _soul(sc_home, "scout")
    assert _line(scout, "Lead:") == "Lead: @mac/default"
    assert "- @mac/coder · role: coder · zone: code · hand off: hermes peer dm mac/coder" in scout
    assert _soul(sc_home, "default") is None


def test_an_unparsable_profile_yaml_is_never_rewritten(sc_home, store, caplog):
    path = sc_home / "profiles" / "tester" / "profile.yaml"
    path.write_text("display_name: Tester\ndescription: [unclosed\n", encoding="utf-8")
    before = path.read_bytes()

    with caplog.at_level("WARNING", logger="soulcomposer"):
        _build(sc_home)

    assert path.read_bytes() == before
    assert any("tester: profile.yaml is not a YAML mapping" in r.getMessage() for r in caplog.records)


def test_a_profile_yaml_with_a_duplicate_key_is_never_rewritten(sc_home, store, caplog):
    path = sc_home / "profiles" / "tester" / "profile.yaml"  # PyYAML takes it, Hermes' ruamel loader refuses it
    path.write_text("display_name: Tester\ndescription: a\ndescription: b\n", encoding="utf-8")
    before = path.read_bytes()

    with caplog.at_level("WARNING", logger="soulcomposer"):
        _build(sc_home)

    assert path.read_bytes() == before
    assert any("tester: profile.yaml is not a YAML mapping" in r.getMessage() for r in caplog.records)


def test_an_invalid_date_in_one_profile_yaml_does_not_stop_the_others(sc_home, store, caplog):
    path = sc_home / "profiles" / "tester" / "profile.yaml"
    path.write_text("description: 2026-11-31\n", encoding="utf-8")
    before = path.read_bytes()

    with caplog.at_level("WARNING", logger="soulcomposer"):
        _build(sc_home)

    assert path.read_bytes() == before
    assert any("tester: profile.yaml is not a YAML mapping" in r.getMessage() for r in caplog.records)
    assert _meta(sc_home, "researcher") == {"description": "researcher", "description_auto": False}
