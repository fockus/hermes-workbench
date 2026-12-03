"""Checks REQ-001, 002, 014, 016, 020 (build from bricks) and REQ-003, 004 (hand edits), scenarios 1-2."""

from __future__ import annotations

import re

import sc_contract_store as st
from sc_contract_harness import require

_NUMBER = re.compile(r"(\d{1,3}(?:,\d{3})+|\d+(?:[.,]\d+)?)\s*([kK])?")
_GROUPED = re.compile(r"\d{1,3}(?:,\d{3})+")


def _built(req, env, name, result) -> str:
    data = st.text(env.soul_md(name))
    require(req, data is not None, "`hermes soul build` wrote no SOUL.md for %s (output: %s)" % (name, result.text[-300:]))
    return data


def check_req_001(load, env, monkeypatch):
    R = "REQ-001"
    t = st.basic(env, monkeypatch)
    result = load().run("build")
    main, coder = _built(R, env, "default", result), _built(R, env, "coder", result)
    require(R, st.in_order(main, [t["identity"], t["rules"], t["working"]]),
            "default's SOUL.md lacks its recipe bricks in order (identity, provider:memory-bank, working)")
    require(R, st.in_order(coder, [t["identity"], t["working"]]) and t["rules"] not in coder,
            "coder's SOUL.md is not its own recipe (identity, working)")
    members = st.team_members(env)
    members[1]["bricks"] = ["working", "identity"]
    st.team(env, members)
    result = load().run("build")
    require(R, st.in_order(_built(R, env, "coder", result), [t["working"], t["identity"]]),
            "coder's SOUL.md does not follow its recipe order (working, identity)")


def check_req_002(load, env, monkeypatch):
    R = "REQ-002"
    t = st.basic(env, monkeypatch)
    surface = load()
    surface.run("build")
    paths = [env.soul_md("default"), env.soul_md("coder")]
    first = [st.read(p) for p in paths]
    hashes = [st.header_hash(d) for d in first]
    require(R, all(hashes), "a built SOUL.md does not start with `<!-- soul-composer: build <hash> -->`")
    stamps = [st.stamp(p) for p in paths]
    surface.run("build")
    require(R, [st.stamp(p) for p in paths] == stamps, "a second build without changes rewrote a SOUL.md")
    st.brick(env, "identity", "# Identity\nYou are a renamed assistant %s.\n" % st.token("identity2"))
    surface.run("build")
    after = [st.text(p) or "" for p in paths]
    require(R, all("renamed assistant" in a and t["identity"] not in a for a in after),
            "an edited brick did not rewrite every SOUL.md built from it")
    require(R, all(st.header_hash(a) not in (None, h) for a, h in zip(after, hashes)),
            "the build hash did not change with the content")


def check_req_014(load, env, monkeypatch):
    R = "REQ-014"
    st.basic(env, monkeypatch)
    st.brick(env, "testing", "## Testing\n- Run the suite.\n")
    members = st.team_members(env) + [st.member("tester", "tester", "tests", ["identity", "testing"], "default")]
    st.team(env, members)
    surface = load()
    surface.run("build")
    old = st.read(env.soul_md("tester"))
    require(R, old is not None, "tester was not built while its bricks existed")
    (env.soul / "bricks" / "testing.md").unlink()
    st.brick(env, "identity", "# Identity\nYou are a changed assistant.\n")
    result = surface.run("build")
    require(R, st.read(env.soul_md("tester")) == old, "a bot whose recipe names a missing brick lost its SOUL.md")
    require(R, result.lines("tester") or result.lines("testing"), "no error names the bot or its missing brick")
    require(R, all("changed assistant" in (st.text(env.soul_md(n)) or "") for n in ("default", "coder")),
            "the other bots were not built because one recipe names a missing brick")


def _sized(lines: list, size: int) -> bool:
    for line in lines:
        for raw, kilo in _NUMBER.findall(line):
            value = float(raw.replace(",", "")) if _GROUPED.fullmatch(raw) and not kilo else float(raw.replace(",", "."))
            for scale in ((1000, 1024) if kilo else (1,)):
                if abs(value * scale - size) <= max(64, size * 0.1):
                    return True
    return False


def check_req_016(load, env, monkeypatch):
    R = "REQ-016"
    st.basic(env, monkeypatch)
    sizes = {"history": 9100, "manual": 8300}
    for name, size in sizes.items():
        st.brick(env, name, ("%s line of filler text.\n" % name) * (size // (len(name) + 22)))
    st.team(env, [st.member("default", "lead", "planning", ["identity", "history", "manual"])])
    result = load().run("build")
    for name in ("identity", "history", "manual"):
        size = len((env.soul / "bricks" / ("%s.md" % name)).read_text(encoding="utf-8"))
        require(R, _sized(result.lines(name), size),
                "an assembled SOUL over 16000 characters gave no warning with the size of brick %s" % name)


def check_req_020(load, env, monkeypatch):
    R = "REQ-020"
    st.basic(env, monkeypatch)
    (env.soul / "bricks").chmod(0o777)
    surface = load()
    result = surface.run("build")
    require(R, st.read(env.soul_md("default")) is None and st.read(env.soul_md("coder")) is None,
            "bricks from a folder writable by others were read into a SOUL.md")
    require(R, result.lines("bricks") or result.lines("writable") or result.lines("trust"),
            "a refused brick folder is not named in the output")
    (env.soul / "bricks").chmod(0o755)
    surface.run("build")
    require(R, st.read(env.soul_md("default")) is not None, "the build stayed refused after the folder was fixed")


def _hand_edited(load, env, monkeypatch) -> tuple:
    st.basic(env, monkeypatch)
    surface = load()
    surface.run("build")
    built = st.read(env.soul_md("coder"))
    edit = st.token("hand-edit")
    edited = built + ("\nA line written by hand %s.\n" % edit).encode()
    env.soul_md("coder").write_bytes(edited)
    return surface, built, edited, edit


def check_req_003(load, env, monkeypatch):
    R = "REQ-003"
    surface, built, edited, _ = _hand_edited(load, env, monkeypatch)
    require(R, built is not None, "coder was not built")
    st.brick(env, "identity", "# Identity\nYou are a moved assistant %s.\n" % st.token("id2"))
    result = surface.run("build")
    require(R, st.read(env.soul_md("coder")) == edited, "a build after a brick change overwrote a hand-edited SOUL.md")
    require(R, result.lines("coder"), "a build left a hand-edited SOUL.md without a warning naming the bot")
    surface.run("build", "--force")
    forced = st.text(env.soul_md("coder")) or ""
    require(R, st.header_hash(forced) and "moved assistant" in forced and "Check before you claim" in forced,
            "`hermes soul build --force` did not write the composed SOUL.md")
    require(R, st.holds_copy(env.home, edited, env.soul_md("coder")),
            "`hermes soul build --force` saved no backup of the hand-edited SOUL.md")


def check_req_004(load, env, monkeypatch):
    R = "REQ-004"
    surface, built, edited, edit = _hand_edited(load, env, monkeypatch)
    require(R, built is not None, "coder was not built")
    result = surface.run("absorb", "coder")
    require(R, any(ln.startswith("+") and edit in ln for ln in result.text.splitlines()),
            "`hermes soul absorb coder` did not show the hand edit as an added diff line")
    require(R, st.read(env.soul_md("coder")) == edited, "`hermes soul absorb` changed the SOUL.md")
