"""soul-composer end to end through Hermes's own plugin loader (Task 12): scenarios 1 and 2 of requirements.md, and
two Hermes homes in one process (I-039): the main home's session start renders the main home's provider."""

from __future__ import annotations

import sys

from sc_e2e_host import discover, install, run, soul, start, text
from sc_int_world import HEADER, brick, recipe, stamp

RULES = "<!-- mb-rules:start -->\n" + "- Rule of the e2e world.\n" * 700 + "<!-- mb-rules:end -->"


def _world(sc_home, monkeypatch, rules=RULES):
    install(sc_home, {"memory-bank": rules})
    brick(sc_home, "identity", "# Identity\nYou are a careful e2e assistant.\n")
    brick(sc_home, "working", "## Working rules\n- Check before you claim.\n")
    recipe(sc_home, "default", ["identity", "provider:memory-bank", "working"])
    recipe(sc_home, "coder", ["identity", "working"])
    return discover(sc_home, monkeypatch)


def test_REQ_001__build_from_bricks_deterministic_and_safe(sc_home, monkeypatch):
    # GIVEN recipes for default and coder, and tester's recipe naming a missing brick
    tester = sc_home / "profiles" / "tester"
    tester.mkdir()
    (tester / "config.yaml").write_text("model: fake\n", encoding="utf-8")
    (tester / "SOUL.md").write_text("old tester soul\n", encoding="utf-8")
    recipe(sc_home, "tester", ["identity", "testing"])
    _world(sc_home, monkeypatch)

    # WHEN hermes soul build runs twice without changes
    rc, out = run("build")
    first = [stamp(soul(sc_home, b)) for b in ("default", "coder")]
    run("build")

    # THEN both carry a build header and the second run wrote nothing; tester keeps its SOUL with an error
    assert rc == 1, out
    assert all(HEADER.match(text(sc_home, b).splitlines()[0]) for b in ("default", "coder"))
    assert [stamp(soul(sc_home, b)) for b in ("default", "coder")] == first
    assert text(sc_home, "tester") == "old tester soul\n" and "tester: skipped" in out, out
    # AND main's oversized SOUL warns with each brick's size
    assert "over 16000" in out and "brick provider:memory-bank is %d characters" % len(RULES) in out, out

    # WHEN the identity brick is edited: both are rewritten
    brick(sc_home, "identity", "# Identity\nYou are a renamed e2e assistant.\n")
    run("build")
    assert all("renamed e2e" in text(sc_home, b) for b in ("default", "coder"))

    # AND a brick folder writable by others refuses the build
    (sc_home / "soul" / "bricks").chmod(0o777)
    rc, out = run("build")
    (sc_home / "soul" / "bricks").chmod(0o755)
    assert rc == 1 and "build refused, nothing written" in out, out


def test_REQ_003__hand_edits_survive_and_can_be_absorbed(sc_home, monkeypatch):
    # GIVEN coder's composed SOUL.md edited by hand
    _world(sc_home, monkeypatch, rules="<!-- mb-rules:start -->\n- One rule.\n<!-- mb-rules:end -->")
    assert run("build")[0] == 0
    edited = soul(sc_home, "coder").read_bytes() + b"\nA line written by hand.\n"
    soul(sc_home, "coder").write_bytes(edited)

    # WHEN build, absorb coder, build --force
    rc, out = run("build")
    assert rc == 1 and soul(sc_home, "coder").read_bytes() == edited and "coder: skipped" in out, out
    rc, out = run("absorb", "coder")
    assert rc == 0 and "+A line written by hand." in out.splitlines(), out

    # THEN the forced build backs the edit up and writes the composed file
    assert run("build", "--force")[0] == 0
    assert soul(sc_home, "coder").with_name("SOUL.md.bak").read_bytes() == edited
    assert HEADER.match(text(sc_home, "coder").splitlines()[0])
    # AND a session start afterwards rewrites nothing
    before = stamp(soul(sc_home, "coder"))
    start()
    assert stamp(soul(sc_home, "coder")) == before


def test_two_homes_in_one_process_render_the_main_homes_provider(sc_home, monkeypatch):
    # GIVEN coder's home discovered first: its memory-bank claims the bare module name
    coder = sc_home / "profiles" / "coder"
    install(coder, {"memory-bank": "rules of coder"}, composer=False)
    discover(coder, monkeypatch)
    assert sys.modules["hermes_plugins.memory_bank"].render_soul_brick() == "rules of coder"

    # WHEN the main home loads its own memory-bank (a __home_ module) and a session starts there
    install(sc_home, {"memory-bank": "rules of main"})
    brick(sc_home, "identity", "# Identity\nYou are the main bot.\n")
    recipe(sc_home, "default", ["identity", "provider:memory-bank"])
    manager = discover(sc_home, monkeypatch)
    assert "__home_" in manager._plugins["memory-bank"].module.__name__
    start()

    # THEN default's SOUL.md holds the main home's rules, never coder's
    assert "rules of main" in text(sc_home) and "rules of coder" not in text(sc_home)
