"""``hermes soul doctor`` (Task 7: REQ-012, the REQ-009 mismatch): each problem once with its profile or host, a
fixed problem leaves the report, and doctor changes no file. Exit 1 only when a build would be refused."""

from __future__ import annotations

import argparse
import socket

import pytest
import yaml
from sc_fakes import install_store, profile


def _member(name, role, host="mac", bricks=("identity",)):
    return {"profile": name, "role": role, "zone": role, "host": host, "bricks": list(bricks)}


@pytest.fixture
def store(sc_home, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "MAC.local")
    root = install_store(sc_home)
    (root / "bricks" / "manual.md").write_text("manual line of filler text.\n" * 640, encoding="utf-8")
    members = yaml.safe_load((root / "team.yaml").read_text(encoding="utf-8"))["members"] + [
        _member("writer", "writer", bricks=("identity", "manual")), _member("ghostbot", "ghost"),
        _member("scout", "scout", host="vps")]
    _team(root, members)
    for name in ("writer", "outsider"):
        profile(sc_home, name)
    _config(sc_home, {"model": "fake", "bot_peers": {"spark": {"url": "http://spark.lan:8377"}},
                      "plugins": {"enabled": ["subagents", "memory-bank"]}})
    _config(sc_home / "profiles" / "coder", {"model": "fake", "plugins": {"enabled": ["subagents"]}})
    _config(sc_home / "profiles" / "writer", {"model": "fake", "plugins": {"enabled": ["subagents", "memory-bank"]}})
    (sc_home / "plugins" / "keep-going").mkdir(parents=True)
    (sc_home / "profiles" / "writer" / "plugins" / "keep-going").mkdir(parents=True)
    return root


def _team(root, members):
    (root / "team.yaml").write_text(yaml.safe_dump({"members": members}, sort_keys=False), encoding="utf-8")


def _config(home, data):
    (home / "config.yaml").write_text(yaml.safe_dump(data), encoding="utf-8")


def _run(capsys, *argv):
    from soulcomposer import cli

    parser = argparse.ArgumentParser(prog="hermes soul")
    cli.setup(parser)
    rc = cli.handle(parser.parse_args(list(argv)))
    out = capsys.readouterr()
    return rc, out.out + out.err


def _tree(root):
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(root.rglob("*"))
            if p.is_file()}


PROBLEMS = {
    "outsider": "outsider: profile is not in team.yaml",
    "ghostbot": "ghostbot: team member has no profile here; create it with `hermes soul new ghostbot --role ghost`",
    "coder-edit": "coder: SOUL.md was edited by hand since its build",
    "writer-size": "writer: SOUL.md is ",
    "vps": "vps: host of scout is missing from bot_peers in config.yaml",
    "coder-plugins": "coder: plugins of the main profile missing here: keep-going, memory-bank",
    "coder-description": "coder: profile.yaml description 'Writes code by hand' differs from its role 'coder'",
}


def _found(out):
    return {key: [ln for ln in out.splitlines() if ln.startswith(text)] for key, text in PROBLEMS.items()}


def test_doctor_reports_each_problem_once_and_drops_it_when_fixed(sc_home, store, capsys):
    _run(capsys, "build")
    coder = sc_home / "profiles" / "coder"
    (coder / "SOUL.md").write_text((coder / "SOUL.md").read_text() + "\nedited by hand\n", encoding="utf-8")
    (coder / "profile.yaml").write_text("description: Writes code by hand\n", encoding="utf-8")
    before = _tree(sc_home)

    rc, out = _run(capsys, "doctor")

    assert rc == 0
    assert {key: len(lines) for key, lines in _found(out).items()} == dict.fromkeys(PROBLEMS, 1), out
    assert _tree(sc_home) == before

    members = yaml.safe_load((store / "team.yaml").read_text(encoding="utf-8"))["members"]
    _team(store, members + [_member("outsider", "outsider")])
    profile(sc_home, "ghostbot")
    (store / "bricks" / "manual.md").write_text("manual line.\n", encoding="utf-8")
    _config(sc_home, {"model": "fake", "bot_peers": {"vps": {"url": "http://vps.lan:8377"}},
                      "plugins": {"enabled": ["subagents"]}})
    (sc_home / "plugins" / "keep-going").rmdir()
    (coder / "profile.yaml").write_text("description: coder\n", encoding="utf-8")
    _run(capsys, "build", "--force")

    rc, out = _run(capsys, "doctor")

    assert rc == 0
    assert _found(out) == dict.fromkeys(PROBLEMS, []), out


def test_doctor_exits_non_zero_only_when_a_build_would_be_refused(sc_home, store, capsys):
    members = yaml.safe_load((store / "team.yaml").read_text(encoding="utf-8"))["members"]
    members[0]["reports_to"] = "coder"
    _team(store, members)

    rc, out = _run(capsys, "doctor")

    assert rc == 1 and "cycle" in out


def test_doctor_compares_enabled_plugins_and_plugin_folders_apart(sc_home, store, capsys):
    _config(sc_home / "profiles" / "coder", {"model": "fake",
                                             "plugins": {"enabled": ["subagents", "memory-bank", "keep-going"]}})

    rc, out = _run(capsys, "doctor")

    assert rc == 0
    assert "coder: plugins of the main profile missing here: keep-going" in out.splitlines(), out


def test_doctor_sees_a_crlf_resave_as_a_hand_edit(sc_home, store, capsys):
    _run(capsys, "build")
    soul = sc_home / "profiles" / "coder" / "SOUL.md"
    soul.write_bytes(soul.read_bytes().replace(b"\n", b"\r\n"))

    rc, out = _run(capsys, "doctor")

    assert rc == 0
    assert "coder: SOUL.md was edited by hand since its build" in out, out
