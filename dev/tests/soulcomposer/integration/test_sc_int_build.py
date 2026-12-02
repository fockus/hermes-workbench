"""Scenarios 1 and 2 of requirements.md over the real wiring (Task 11): build from bricks, deterministic and safe
(REQ-001/002/014/016/020), and hand edits that survive a build and can be absorbed (REQ-003/004)."""

from __future__ import annotations

import pytest
from sc_int_world import HEADER, World, stamp

IDENTITY = "# Identity\nYou are a careful integration assistant.\n"
WORKING = "## Working rules\n- Check before you claim.\n"
RULES = "<!-- mb-rules:start -->\n## Key rules\n" + "- Rule of the integration world.\n" * 560 + "<!-- mb-rules:end -->"


@pytest.fixture
def world(sc_home):
    w = World(sc_home)
    w.brick("identity", IDENTITY)
    w.brick("working", WORKING)
    w.provider("memory-bank", lambda: RULES)
    w.recipe("default", ["identity", "provider:memory-bank", "working"])
    w.recipe("coder", ["identity", "working"])
    return w


def test_REQ_001__build_from_bricks_deterministic_and_safe(world):
    # GIVEN a tester recipe naming a missing brick, tester holding an old SOUL.md
    world.profile("tester")
    world.recipe("tester", ["identity", "testing"])
    world.soul("tester").write_text("old tester soul\n", encoding="utf-8")

    # WHEN hermes soul build runs twice without changes
    rc, out = world.run("build")
    first = [stamp(world.soul(b)) for b in ("default", "coder")]
    world.run("build")

    # THEN main and coder have a build header, the second run wrote nothing
    assert rc == 1, out  # tester is skipped
    for bot in ("default", "coder"):
        assert HEADER.match(world.text(bot).splitlines()[0])
    assert [stamp(world.soul(b)) for b in ("default", "coder")] == first
    assert world.text("default").index("careful") < world.text("default").index("Rule of the integration")
    # AND tester keeps its old SOUL with an error, main's 18K SOUL warns with every brick size
    assert world.text("tester") == "old tester soul\n"
    assert any(line.startswith("tester: skipped") and "testing" in line for line in out.splitlines()), out
    assert "over 16000" in out and "brick provider:memory-bank is %d characters" % len(RULES) in out, out

    # WHEN the identity brick is edited: both are rewritten with the new text
    world.brick("identity", "# Identity\nYou are a renamed integration assistant.\n")
    world.run("build")
    assert all("renamed integration" in world.text(b) for b in ("default", "coder"))

    # AND a store folder writable by others is refused: nothing is read or written
    before = [stamp(world.soul(b)) for b in ("default", "coder")]
    world.brick("identity", "# Identity\nYou are an untrusted assistant.\n")
    (world.store / "bricks").chmod(0o777)
    rc, out = world.run("build")
    (world.store / "bricks").chmod(0o755)
    assert rc == 1 and "build refused, nothing written" in out and "bricks" in out, out
    assert [stamp(world.soul(b)) for b in ("default", "coder")] == before


def test_REQ_003__hand_edits_survive_and_can_be_absorbed(world):
    # GIVEN coder's composed SOUL.md edited by hand after its last build
    assert world.run("build")[0] == 0
    edited = world.soul("coder").read_bytes() + b"\nA line written by hand.\n"
    world.soul("coder").write_bytes(edited)
    world.brick("working", WORKING + "- Keep diffs small.\n")

    # WHEN hermes soul build: the file stays as edited, with a warning naming coder
    rc, out = world.run("build")
    assert world.soul("coder").read_bytes() == edited
    assert rc == 1 and any(line.startswith("coder: skipped") for line in out.splitlines()), out

    # THEN absorb prints the hand edit as an added line of a diff against the build, writing nothing
    rc, out = world.run("absorb", "coder")
    assert rc == 0 and "+A line written by hand." in out.splitlines(), out
    assert world.soul("coder").read_bytes() == edited

    # AND build --force saves the edited file as SOUL.md.bak and writes the composed one
    assert world.run("build", "--force")[0] == 0
    assert world.soul("coder").with_name("SOUL.md.bak").read_bytes() == edited
    assert HEADER.match(world.text("coder").splitlines()[0]) and "Keep diffs small." in world.text("coder")
