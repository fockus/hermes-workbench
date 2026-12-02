"""``hermes soul import`` (Task 8, REQ-013) on a synthetic 18.5 KB main SOUL.md (fixtures/import): the identity
paragraph twice, an mb-rules block, working rules and the Orchestrator block. Providers are fake loaded plugin
modules whose renders are the fixture blocks; nothing reads the user's own SOUL.md."""

from __future__ import annotations

import argparse
import socket
import sys
import types
from pathlib import Path

import pytest
import yaml

FIXTURES = Path(__file__).with_name("fixtures") / "import"
ORIGINAL = (FIXTURES / "SOUL.md").read_bytes()


@pytest.fixture
def main(sc_home, monkeypatch):
    monkeypatch.setattr(socket, "gethostname", lambda: "MAC.local")
    parent = types.ModuleType("hermes_plugins")
    parent.__path__ = []
    monkeypatch.setitem(sys.modules, "hermes_plugins", sys.modules.get("hermes_plugins", parent))
    renders = {name: (FIXTURES / ("%s.md" % name)).read_text(encoding="utf-8") for name in ("memory-bank", "subagents")}
    for name in renders:
        module = types.ModuleType("hermes_plugins.%s" % name.replace("-", "_"))
        module.render_soul_brick = lambda name=name: renders[name]
        monkeypatch.setitem(sys.modules, module.__name__, module)
    (sc_home / "SOUL.md").write_bytes(ORIGINAL)
    return renders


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


def _squash(text):
    return "".join(text.split())


def test_the_import_round_trips_reports_the_duplicate_and_keeps_a_backup(sc_home, main, capsys):
    rc, out = _run(capsys, "import")

    assert rc == 0, out
    soul = (sc_home / "SOUL.md").read_text(encoding="utf-8")
    header, _, body = soul.partition("\n")
    assert header.startswith("<!-- soul-composer: build ") and _squash(body) == _squash(ORIGINAL.decode())
    assert len([ln for ln in out.splitlines() if "duplicated paragraph" in ln]) == 1
    assert (sc_home / "SOUL.md.bak").read_bytes() == ORIGINAL
    store = sc_home / "soul"
    assert (store / ".gitignore").read_text() == ".cache/\n"
    recipe = yaml.safe_load((store / "recipes" / "default.yaml").read_text())["bricks"]
    assert recipe == ["main-0", "provider:memory-bank", "main-1", "main-2", "main-3", "provider:subagents"]
    member = yaml.safe_load((store / "team.yaml").read_text())["members"]
    assert [(m["profile"], m["host"], m["bricks"]) for m in member] == [("default", "mac", recipe)]
    assert (store / "bricks" / "main-1.md").read_text().startswith("## Working rules")


def test_a_differing_render_writes_nothing_and_prints_the_diff(sc_home, main, capsys):
    main["memory-bank"] = main["memory-bank"].replace("Rule 07:", "Rule 07 changed:")
    before = _tree(sc_home)

    rc, out = _run(capsys, "import")

    assert rc == 1
    lines = out.splitlines()
    assert any(ln.startswith("+") and "Rule 07 changed:" in ln for ln in lines)
    assert any(ln.startswith("-") and "Rule 07:" in ln for ln in lines)
    assert _tree(sc_home) == before and not (sc_home / "soul").exists()


def test_an_unavailable_provider_writes_nothing_and_is_named(sc_home, main, capsys, monkeypatch):
    monkeypatch.delitem(sys.modules, "hermes_plugins.subagents")
    before = _tree(sc_home)

    rc, out = _run(capsys, "import")

    assert rc == 1 and "subagents" in out
    assert _tree(sc_home) == before


def test_an_existing_brick_named_main_0_is_kept(sc_home, main, capsys):
    store = sc_home / "soul"
    (store / "bricks").mkdir(parents=True)
    (store / "bricks" / "main-0.md").write_text("The user's own main-0 brick.\n", encoding="utf-8")
    kept = (store / "bricks" / "main-0.md").read_bytes()

    rc, out = _run(capsys, "import")

    assert rc == 0, out
    assert (store / "bricks" / "main-0.md").read_bytes() == kept
    recipe = yaml.safe_load((store / "recipes" / "default.yaml").read_text())["bricks"]
    assert "main-0" not in recipe and recipe[0] == "main-1"


def test_import_without_team_yaml_refuses_while_other_recipes_are_built(sc_home, main, capsys):
    store = sc_home / "soul"
    (store / "recipes").mkdir(parents=True)
    (store / "recipes" / "coder.yaml").write_text("bricks: [identity]\n", encoding="utf-8")
    before = _tree(sc_home)

    rc, out = _run(capsys, "import")

    assert rc == 1 and "coder" in out and "nothing written" in out
    assert _tree(sc_home) == before


def _refuse_publish(sc_home, tmp_path):
    target = tmp_path / "elsewhere.md"
    target.write_bytes(ORIGINAL)
    (sc_home / "SOUL.md").unlink()
    (sc_home / "SOUL.md").symlink_to(target)  # the publish refuses a symbolic link after the store is written
    return target


def _names_bytes(root):
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in sorted(root.rglob("*"))}


def test_a_refused_publish_on_a_fresh_home_leaves_no_store(sc_home, main, capsys, tmp_path):
    target = _refuse_publish(sc_home, tmp_path)

    rc, out = _run(capsys, "import")

    assert rc == 1
    assert "soul-composer: import refused at publish, the store is rolled back: " in out, out
    assert not (sc_home / "soul").exists()
    assert target.read_bytes() == ORIGINAL


def test_a_refused_publish_restores_an_existing_store(sc_home, main, capsys, tmp_path):
    store = sc_home / "soul"
    (store / "bricks").mkdir(parents=True)
    (store / "recipes").mkdir()
    (store / "bricks" / "main-0.md").write_text("# Old main\nkept as it is\n", encoding="utf-8")
    (store / "recipes" / "coder.yaml").write_text("bricks: [main-0]\n", encoding="utf-8")
    members = [{"profile": "default", "role": "lead", "zone": "main", "host": "mac", "bricks": ["main-0"]},
               {"profile": "coder", "role": "coder", "zone": "code", "reports_to": "default", "host": "mac",
                "bricks": ["main-0"]}]
    (store / "team.yaml").write_text(yaml.safe_dump({"members": members}, sort_keys=False), encoding="utf-8")
    _refuse_publish(sc_home, tmp_path)
    before = _names_bytes(store)

    rc, out = _run(capsys, "import")

    assert rc == 1 and "the store is rolled back" in out, out
    assert _names_bytes(store) == before and not (store / ".gitignore").exists()


def test_a_write_failing_partway_rolls_back_the_bricks_already_written(sc_home, main, capsys):
    store = sc_home / "soul"
    (store / "bricks").mkdir(parents=True)
    (store / "recipes").mkdir()
    store.chmod(0o555)  # the bricks and the recipe land in their writable folders, team.yaml in soul/ is refused
    try:
        rc, out = _run(capsys, "import")
    finally:
        store.chmod(0o755)

    assert rc == 1 and "the store is rolled back" in out, out
    assert sorted(p.name for p in store.rglob("main-*")) == [] and not (store / "recipes" / "default.yaml").exists()
    assert (sc_home / "SOUL.md").read_bytes() == ORIGINAL


def test_the_publish_reuses_the_checked_provider_render(sc_home, main, capsys):
    calls = []

    def once():
        calls.append(1)
        return main["subagents"] if len(calls) == 1 else ""

    sys.modules["hermes_plugins.subagents"].render_soul_brick = once

    rc, out = _run(capsys, "import")

    assert rc == 0, out
    assert _squash(main["subagents"]) in _squash((sc_home / "SOUL.md").read_text(encoding="utf-8"))


def test_ctrl_c_during_the_publish_rolls_back_and_is_re_raised(sc_home, main, capsys, monkeypatch):
    from soulcomposer import build

    def interrupted(*_):
        raise KeyboardInterrupt

    monkeypatch.setattr(build, "build_one", interrupted)  # Ctrl-C during the SOUL.md.lock wait

    with pytest.raises(KeyboardInterrupt):
        _run(capsys, "import")

    assert not (sc_home / "soul").exists() and (sc_home / "SOUL.md").read_bytes() == ORIGINAL


def test_a_refused_publish_is_rolled_back_even_when_its_report_cannot_be_printed(sc_home, main, capsys, tmp_path,
                                                                                monkeypatch):
    from soulcomposer import cli

    def broken_pipe(_):
        raise BrokenPipeError("stdout closed")

    _refuse_publish(sc_home, tmp_path)
    monkeypatch.setattr(cli, "report", broken_pipe)

    rc, out = _run(capsys, "import")

    assert rc == 1 and "the store is rolled back" in out, out
    assert not (sc_home / "soul").exists()


@pytest.mark.parametrize("name", ["team.yaml", "recipes/default.yaml"])
def test_a_symlinked_store_file_refuses_the_import_and_writes_nothing(sc_home, main, capsys, tmp_path, name):
    target = tmp_path / "linked.yaml"
    target.write_text("bricks: [main-0]\n", encoding="utf-8")
    link = sc_home / "soul" / name
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(target)
    before = _names_bytes(sc_home / "soul")

    rc, out = _run(capsys, "import")

    assert rc == 1 and "nothing written" in out and "not a regular file" in out, out
    assert _names_bytes(sc_home / "soul") == before and link.is_symlink()
    assert target.read_text(encoding="utf-8") == "bricks: [main-0]\n"
