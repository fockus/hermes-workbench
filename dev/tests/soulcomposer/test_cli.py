"""``hermes soul`` build, new and absorb (Task 7: REQ-004, REQ-011; I-039 a, b, c and the launch form d).

The commands run through their own argparse tree under the temporary HOME; ``hermes`` is a real fake script first
on PATH that logs its argv (``$SC_HERMES_LOG``) and makes ``profile create <name> --clone-from <source>`` like Hermes does."""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys

import pytest
import yaml
from sc_fakes import install_store

FAKE_HERMES = r'''
import json, os, shutil, sys
with open(os.environ["SC_HERMES_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
if os.path.exists(os.environ["SC_HERMES_LOG"] + ".fail"):
    print("profile create failed on purpose", file=sys.stderr)
    sys.exit(3)
args = sys.argv[1:]
if args[:2] == ["profile", "create"]:
    root = os.path.join(os.environ["HOME"], ".hermes")
    target = os.path.join(root, "profiles", args[2])
    os.makedirs(target)
    source = args[args.index("--clone-from") + 1] if "--clone-from" in args else None
    home = root if source in (None, "default") else os.path.join(root, "profiles", source)
    for rel in ("config.yaml", "SOUL.md"):
        if source is not None and os.path.isfile(os.path.join(home, rel)):
            shutil.copy2(os.path.join(home, rel), os.path.join(target, rel))
'''


@pytest.fixture
def store(sc_home, monkeypatch, tmp_path):
    monkeypatch.setattr(socket, "gethostname", lambda: "MAC.local")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "hermes").write_text("#!%s -I\n%s" % (sys.executable, FAKE_HERMES), encoding="utf-8")
    (bin_dir / "hermes").chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(bin_dir), os.environ.get("PATH", "")]))
    monkeypatch.setenv("SC_HERMES_LOG", str(tmp_path / "hermes.jsonl"))
    return install_store(sc_home)


def _run(capsys, *argv):
    from soulcomposer import cli

    parser = argparse.ArgumentParser(prog="hermes soul")
    cli.setup(parser)
    rc = cli.handle(parser.parse_args(list(argv)))
    out = capsys.readouterr()
    return rc, out.out + out.err


def _calls(tmp_path):
    log = tmp_path / "hermes.jsonl"
    return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []


def _tree(root):
    return {str(p.relative_to(root)): (p.read_bytes(), p.stat().st_mtime_ns) for p in sorted(root.rglob("*"))
            if p.is_file()}


def _members(store):
    return yaml.safe_load((store / "team.yaml").read_text(encoding="utf-8"))["members"]


def _team(store, members):
    (store / "team.yaml").write_text(yaml.safe_dump({"members": members}, sort_keys=False), encoding="utf-8")


def test_build_prints_one_line_per_bot(sc_home, store, capsys):
    rc, out = _run(capsys, "build")

    assert rc == 0
    assert [ln.split(" — ")[0] for ln in out.splitlines()] == ["default: written", "coder: written"]
    rc, out = _run(capsys, "build")
    assert rc == 0 and [ln.split(" — ")[0] for ln in out.splitlines()] == ["default: unchanged", "coder: unchanged"]


@pytest.mark.parametrize("change, needle", [({"reports_to": "coder"}, "cycle"), ({"host": None}, "coder has no host")])
def test_build_refuses_a_bad_team_writing_nothing(sc_home, store, capsys, change, needle):
    members = _members(store)
    members[0 if "reports_to" in change else 1].update(change)
    _team(store, members)
    before = _tree(sc_home)

    rc, out = _run(capsys, "build")

    assert rc == 1
    assert "soul-composer: build refused, nothing written:" in out and needle in out
    assert _tree(sc_home) == before


def test_an_empty_team_prints_nothing_built(sc_home, store, capsys):
    _team(store, [])

    rc, out = _run(capsys, "build")

    assert rc == 0 and "nothing built" in out
    assert not list(sc_home.rglob("SOUL.md"))


def test_build_skips_a_member_without_a_profile_and_says_so(sc_home, store, capsys):
    _team(store, _members(store) + [{"profile": "tester", "role": "tester", "zone": "tests", "host": "mac",
                                     "bricks": ["identity"]}])

    rc, out = _run(capsys, "build")

    assert rc == 1
    assert any(ln.startswith("tester: skipped — ") and "no profile" in ln for ln in out.splitlines())


def test_new_clones_the_profile_registers_the_member_and_builds_only_it(sc_home, store, capsys, tmp_path):
    members = _members(store)
    members[0]["bricks"].append("team")  # the clone's Team block differs from the main bot's
    _team(store, members)
    _run(capsys, "build")
    lead = (sc_home / "SOUL.md").stat().st_mtime_ns
    before = _members(store)

    rc, out = _run(capsys, "new", "reviewer", "--role", "reviewer")

    assert rc == 0, out
    assert _calls(tmp_path) == [["profile", "create", "reviewer", "--clone-from", "default"]]
    assert _members(store) == before + [{"profile": "reviewer", "role": "reviewer", "zone": "reviewer", "host": "mac",
                                         "bricks": ["identity", "provider:memory-bank", "working", "team"]}]
    assert yaml.safe_load((store / "recipes" / "reviewer.yaml").read_text())["bricks"] == _members(store)[0]["bricks"]
    assert (sc_home / "profiles" / "reviewer" / "SOUL.md").read_text().startswith("<!-- soul-composer: build ")
    assert (sc_home / "SOUL.md").stat().st_mtime_ns == lead
    assert [ln.split(" — ")[0] for ln in out.splitlines()] == ["reviewer: written"]


def test_a_failing_profile_create_writes_nothing(sc_home, store, capsys, tmp_path):
    (tmp_path / "hermes.jsonl.fail").touch()
    before = _tree(store)

    rc, out = _run(capsys, "new", "reviewer", "--role", "reviewer")

    assert rc == 1 and "failed on purpose" in out
    assert _tree(store) == before and not (store / ".gitignore").exists()


def test_new_keeps_the_store_gitignore_with_cache_once(sc_home, store, capsys):
    (store / ".gitignore").write_text("notes.txt\n", encoding="utf-8")

    assert _run(capsys, "new", "reviewer", "--role", "reviewer")[0] == 0
    assert _run(capsys, "new", "writer", "--role", "docs")[0] == 0

    assert (store / ".gitignore").read_text() == "notes.txt\n.cache/\n"


def test_new_creates_a_0644_gitignore_covering_cache(sc_home, store, capsys):
    assert _run(capsys, "new", "reviewer", "--role", "reviewer")[0] == 0

    ignore = store / ".gitignore"
    assert ignore.read_text() == ".cache/\n" and ignore.stat().st_mode & 0o777 == 0o644


def test_every_launch_is_hermes_found_on_path(sc_home, store, capsys, monkeypatch):
    launched, real = [], subprocess.Popen.__init__

    def record(self, args, *a, **k):
        launched.append(list(args) if isinstance(args, (list, tuple)) else args)
        real(self, args, *a, **k)

    monkeypatch.setattr(subprocess.Popen, "__init__", record)

    _run(capsys, "new", "reviewer", "--role", "reviewer")

    assert launched and all(isinstance(a, list) and a[0] == "hermes" for a in launched), launched


def test_absorb_prints_the_hand_edit_and_writes_nothing(sc_home, store, capsys):
    _run(capsys, "build")
    soul = sc_home / "profiles" / "coder" / "SOUL.md"
    soul.write_text(soul.read_text() + "\nA line written by hand.\n", encoding="utf-8")
    before = _tree(sc_home)

    rc, out = _run(capsys, "absorb", "coder")

    assert rc == 0
    assert "+A line written by hand." in out.splitlines()
    assert _tree(sc_home) == before
    rc, out = _run(capsys, "absorb", "ghost")
    assert rc == 1 and "ghost" in out


def test_new_for_a_member_without_a_profile_keeps_its_team_bricks(sc_home, store, capsys):
    tester = {"profile": "tester", "role": "tester", "zone": "tests", "host": "mac", "bricks": ["identity"]}
    _team(store, _members(store) + [tester])

    rc, out = _run(capsys, "new", "tester", "--role", "tester")

    assert rc == 0, out
    assert not (store / "recipes" / "tester.yaml").exists()
    assert _members(store)[-1] == tester


def test_new_refuses_a_member_of_another_host_before_any_launch(sc_home, store, capsys, tmp_path):
    _team(store, _members(store) + [{"profile": "scout", "role": "scout", "zone": "scout", "host": "vps",
                                     "bricks": ["identity"]}])
    before = _tree(sc_home)

    rc, out = _run(capsys, "new", "scout", "--role", "scout")

    assert rc == 1 and "scout is a team member of host vps; nothing written" in out
    assert _calls(tmp_path) == [] and _tree(sc_home) == before


def test_new_without_team_yaml_refuses_while_other_recipes_are_built(sc_home, store, capsys, tmp_path):
    (store / "team.yaml").unlink()
    before = _tree(sc_home)

    rc, out = _run(capsys, "new", "reviewer", "--role", "reviewer")

    assert rc == 1 and "coder" in out
    assert _calls(tmp_path) == [] and _tree(sc_home) == before
