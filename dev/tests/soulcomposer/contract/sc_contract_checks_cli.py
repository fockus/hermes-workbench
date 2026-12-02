"""Checks REQ-010..013 (session start, new, doctor, import), scenario 5."""

from __future__ import annotations

import sc_contract_fakes as fakes
import sc_contract_store as st
import yaml
from sc_contract_harness import require


def check_req_010(load, env, monkeypatch):
    R = "REQ-010"
    st.basic(env, monkeypatch)
    members = st.team_members(env) + [st.member("scout", "scout", "remote", ["identity"], "default", host="vps")]
    st.team(env, members, profiles=False)
    load("default").session_start()
    for name in ("default", "coder"):
        require(R, st.header_hash(st.read(env.soul_md(name))),
                "a session start in the main profile did not build %s" % name)
    require(R, not env.profile("scout").exists(), "a session start built a member of another machine")
    st.brick(env, "identity", "# Identity\nYou are a session-start assistant.\n")
    stamps = [st.stamp(env.soul_md(n)) for n in ("default", "coder")]
    load("coder").session_start()
    require(R, [st.stamp(env.soul_md(n)) for n in ("default", "coder")] == stamps,
            "a session start in a profile other than the main one wrote a SOUL.md")
    load("default").run("build")
    require(R, all("session-start assistant" in (st.text(env.soul_md(n)) or "") for n in ("default", "coder")),
            "`hermes soul build` did not build every local team profile")


def check_req_011(load, env, monkeypatch):
    R = "REQ-011"
    st.basic(env, monkeypatch)
    members = st.team_members(env)
    members[0]["bricks"] = members[0]["bricks"] + ["team"]
    st.team(env, members)
    fakes.fake_create_profile(env, monkeypatch)  # before the import: a product may bind it at import time
    surface = load()
    surface.run("build")
    main = st.read(env.soul_md("default"))
    result = surface.run("new", "reviewer", "--role", "reviewer")
    created = [c for c in fakes.calls(env.root, "hermes", "create_profile")
               if "reviewer" in c["argv"] and (c["tool"] == "create_profile" or "create" in c["argv"])]
    require(R, created, "`hermes soul new` did not create the profile with `hermes profile create` (%s)"
            % result.text[-300:])
    require(R, any(a == "--clone" or a.startswith("--clone-from") for c in created for a in c["argv"])
            and not any(a == "--clone-all" for c in created for a in c["argv"]),
            "`hermes soul new` created the profile without --clone")
    require(R, any(m.get("profile") == "reviewer" and m.get("role") == "reviewer" for m in st.team_members(env)),
            "`hermes soul new` did not add the bot with its role to team.yaml")
    soul = st.read(env.soul_md("reviewer"))
    require(R, st.header_hash(soul) and soul != main, "`hermes soul new` did not build the new bot's SOUL.md")


def check_req_012(load, env, monkeypatch):
    R = "REQ-012"
    st.basic(env, monkeypatch)
    st.brick(env, "manual", "manual line of filler text.\n" * 640)
    members = st.team_members(env) + [
        st.member("writer", "writer", "docs", ["identity", "manual"], "default"),
        st.member("ghostbot", "ghost", "nothing", ["identity"], "default"),
        st.member("scout", "scout", "remote", ["identity"], "default", host="vps")]
    st.team(env, members, profiles=False)
    for name in ("coder", "writer", "kanban-accept"):
        st.profile(env, name)
    config = yaml.safe_load((env.hermes / "config.yaml").read_text(encoding="utf-8"))
    config["bot_peers"] = {"spark": {"url": "http://spark.lan:8377"}}
    (env.hermes / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    surface = load()
    surface.run("build")
    coder = env.soul_md("coder")
    require(R, coder.is_file(), "coder was not built")
    coder.write_text(coder.read_text(encoding="utf-8") + "\nedited by hand\n", encoding="utf-8")
    result = surface.run("doctor")
    for needle, what in (("kanban-accept", "a profile missing from team.yaml"),
                         ("ghostbot", "a team member of this machine without a profile"),
                         ("coder", "a hand-edited SOUL file"), ("writer", "an oversized SOUL file"),
                         ("vps", "a remote host missing from bot_peers")):
        require(R, result.lines(needle), "`hermes soul doctor` does not report %s (%s)" % (what, needle))
    st.team(env, members + [st.member("kanban-accept", "acceptance", "kanban", ["identity"], "default")],
            profiles=False)
    st.profile(env, "ghostbot")
    st.brick(env, "manual", "manual line of filler text.\n" * 40)
    config["bot_peers"]["vps"] = {"url": "http://vps.lan:8377"}
    (env.hermes / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    surface.run("build", "--force")
    fixed = surface.run("doctor")
    for needle in ("kanban-accept", "ghostbot", "coder", "writer", "vps"):
        require(R, len(fixed.lines(needle)) < len(result.lines(needle)),
                "`hermes soul doctor` reports %s the same after its problem was fixed: not a diagnosis" % needle)


def _main_soul(rules: str, orch: str, ident: str) -> str:
    para = "You are Hermes, the user's assistant %s. You answer briefly and check your work." % ident
    return ("# Identity\n\n%s\n\n%s\n\n## Working rules\n\n- Verify before you claim.\n- Keep diffs small.\n\n"
            "%s\n\n%s\n" % (para, rules, para, orch))


def check_req_013(load, env, monkeypatch):
    R = "REQ-013"
    rules = "%s\n## Key rules\n- %s\n%s" % (st.MB_START, st.token("rules"), st.MB_END)
    orch = "%s\n## Orchestrator\n- %s\n%s" % (st.OR_START, st.token("orch"), st.OR_END)
    render = {"mb": "%s\n## Key rules\n- something else\n%s" % (st.MB_START, st.MB_END)}
    st.providers(monkeypatch, memory_bank=lambda: render["mb"], subagents=lambda: orch)
    ident = st.token("identity")
    original = _main_soul(rules, orch, ident).encode()
    main = env.soul_md("default")
    main.write_bytes(original)
    st.brick(env, "identity", "# Identity\nThe user's own brick %s.\n" % st.token("own"))
    st.brick(env, "main-0", "The user's own main-0 brick %s.\n" % st.token("main-0"))
    lead = {"role": st.token("role"), "zone": st.token("zone")}
    st.team(env, [st.member("default", lead["role"], lead["zone"], ["identity"])], profiles=False)
    own = {p.name: p.read_bytes() for p in (env.soul / "bricks").iterdir()}
    before = st.snapshot(env.hermes, skip=("logs",))
    surface = load()
    refused = surface.run("import")
    require(R, st.snapshot(env.hermes, skip=("logs",)) == before,
            "`hermes soul import` wrote files although the build does not reproduce SOUL.md")
    require(R, any(ln[:1] in "+-" and ln[:3] not in ("+++", "---") for ln in refused.text.splitlines() if ln),
            "a refused `hermes soul import` showed no diff")
    render["mb"] = rules
    result = surface.run("import")
    now = main.read_text(encoding="utf-8")
    require(R, st.header_hash(now), "`hermes soul import` did not write the composed SOUL.md (%s)" % result.text[-300:])
    require(R, st.squash(st.body(now)) == st.squash(original.decode()),
            "the imported build does not reproduce the old SOUL.md up to whitespace")
    require(R, st.holds_copy(env.home, original, main), "`hermes soul import` kept no backup of the old SOUL.md")
    require(R, result.lines("duplicat"), "`hermes soul import` did not report the duplicated paragraph")
    require(R, all(st.read(env.soul / "bricks" / n) == data for n, data in own.items()),
            "`hermes soul import` overwrote a brick that existed before")
    kept = [m for m in st.team_members(env) if m.get("profile") == "default"]
    require(R, kept and all(kept[0].get(k) == v for k, v in lead.items()),
            "`hermes soul import` dropped the main bot's role or zone from team.yaml")
    render["mb"] = "%s\n## Key rules\n- %s\n%s" % (st.MB_START, st.token("rules2"), st.MB_END)
    load().run("build")
    built = main.read_text(encoding="utf-8")
    require(R, st.squash(st.body(built)) == st.squash(original.decode().replace(rules, render["mb"])),
            "`hermes soul build` after an import does not build the main bot from the imported recipe")
