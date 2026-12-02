"""Checks REQ-005, 015 (provider bricks) and REQ-006..009 (team), scenarios 3-4."""

from __future__ import annotations

import sys

import sc_contract_store as st
import yaml
from sc_contract_harness import require


def check_req_005(load, env, monkeypatch):
    R = "REQ-005"
    st.basic(env, monkeypatch)
    live = {"mb": st.token("mb"), "sa": st.token("sa"), "calls": 0, "on": True}

    def mb():
        live["calls"] += 1
        return "%s\n- rules %s\n%s" % (st.MB_START, live["mb"], st.MB_END)

    st.providers(monkeypatch, memory_bank=mb,
                 subagents=lambda: ("%s\n- orchestrate %s\n%s" % (st.OR_START, live["sa"], st.OR_END)
                                    if live["on"] else None))
    st.team(env, [st.member("default", "lead", "planning",
                            ["identity", "provider:memory-bank", "provider:subagents", "working"])])
    surface = load()
    surface.run("build")
    first = st.text(env.soul_md("default")) or ""
    require(R, live["mb"] in first and live["sa"] in first,
            "the memory-bank and subagents blocks are not in SOUL.md through render_soul_brick")
    require(R, live["calls"] >= 1 and st.header_hash(first),
            "SOUL.md lacks the composer header the providers skip their own sync on")
    live["mb"], live["sa"] = st.token("mb2"), st.token("sa2")
    surface.run("build")
    again = st.text(env.soul_md("default")) or ""
    require(R, live["mb"] in again and live["sa"] in again,
            "a changed provider render did not reach SOUL.md: the brick is a copy, not its plugin source")
    live["on"] = False
    surface.run("build")
    off = st.text(env.soul_md("default")) or ""
    require(R, live["mb"] in off and st.OR_START not in off,
            "a disabled provider (render None) kept its block in SOUL.md from the cache")
    live["on"] = True
    surface.run("build")
    monkeypatch.delitem(sys.modules, "hermes_plugins.subagents")
    surface.run("build")
    gone = st.text(env.soul_md("default")) or ""
    require(R, live["mb"] in gone and st.OR_START not in gone,
            "a provider plugin that is not loaded kept its block in SOUL.md from the cache")


def check_req_015(load, env, monkeypatch):
    R = "REQ-015"
    st.basic(env, monkeypatch)
    first = st.token("wiki")
    state = {"fail": False, "wiki": first}

    def render():
        if state["fail"]:
            raise RuntimeError("llm-wiki render failed")
        return "## Wiki\n- notes %s" % state["wiki"]

    st.providers(monkeypatch, llm_wiki=render)
    st.team(env, [st.member("default", "lead", "planning", ["identity", "provider:llm-wiki"])])
    load().run("build")
    require(R, first in (st.text(env.soul_md("default")) or ""), "the llm-wiki brick was not built")
    state["wiki"] = wiki = st.token("wiki2")
    load().run("build")
    require(R, wiki in (st.text(env.soul_md("default")) or ""), "a changed llm-wiki render was not built")
    state["fail"] = True
    st.brick(env, "identity", "# Identity\nYou are a reworded assistant.\n")
    result = load().run("build")
    soul = st.text(env.soul_md("default")) or ""
    require(R, "reworded assistant" in soul and wiki in soul and first not in soul,
            "a failing provider did not fall back to its last cached render")
    require(R, result.lines("llm-wiki") or result.lines("llm_wiki"), "the provider fallback gave no warning")


def _team(env, monkeypatch, remote: bool = True) -> dict:
    st.basic(env, monkeypatch)
    z = {n: st.token("zone-%s" % n) for n in ("default", "coder", "tester", "researcher", "scout")}
    r = {n: st.token("role-%s" % n) for n in z}
    recipe = ["identity", "team"]
    members = [st.member("default", r["default"], z["default"], recipe),
               st.member("coder", r["coder"], z["coder"], recipe, "default"),
               st.member("tester", r["tester"], z["tester"], recipe, "default"),
               st.member("researcher", r["researcher"], z["researcher"], recipe)]
    if remote:
        members.append(st.member("scout", r["scout"], z["scout"], recipe, "default", host="vps"))
    st.team(env, members, profiles=False)
    for m in members[1:4]:
        st.profile(env, m["profile"])
    return {"zone": z, "role": r, "members": members}


def check_req_006(load, env, monkeypatch):
    R = "REQ-006"
    t = _team(env, monkeypatch)
    st.profile(env, "outsider")
    load().run("build")
    for name in ("default", "coder", "tester", "researcher"):
        soul = st.text(env.soul_md(name)) or ""
        require(R, t["role"][name] in soul and t["zone"][name] in soul,
                "%s's SOUL.md does not carry its role and zone from team.yaml" % name)
    require(R, st.read(env.soul_md("outsider")) is None, "a profile not listed in team.yaml was built")


def check_req_007(load, env, monkeypatch):
    R = "REQ-007"
    t = _team(env, monkeypatch)
    surface = load()
    surface.run("build")
    for name in ("default", "coder", "tester", "researcher"):
        soul = st.text(env.soul_md(name)) or ""
        missing = [n for n, z in t["zone"].items() if z not in soul]
        require(R, not missing, "%s's Team block lacks the zones of %s" % (name, missing))
        require(R, "message_agent" in soul, "%s's Team block does not say to hand work over with message_agent" % name)
        require(R, "hermes peer dm" in soul and "@vps/scout" in soul,
                "%s's Team block does not address the remote member as @vps/scout through hermes peer dm" % name)
    lead = st.text(env.soul_md("default")) or ""
    require(R, "coder" in lead and "tester" in lead, "the lead's Team block does not name its reports")
    coder = st.text(env.soul_md("coder")) or ""
    require(R, "default" in coder or "@hermes" in coder, "coder's Team block does not name its lead")
    require(R, "tester" in coder and "researcher" in coder, "coder's Team block does not name its peers")
    before = {n: st.text(env.soul_md(n)) for n in ("coder", "tester")}
    members = [dict(m, reports_to="coder") if m["profile"] == "tester" else m for m in t["members"]]
    st.team(env, members, profiles=False)
    surface.run("build")
    changed = [n for n in before if st.text(env.soul_md(n)) != before[n]]
    require(R, changed == ["coder", "tester"],
            "moving tester under coder did not change coder's reports and tester's lead (changed: %s)" % changed)
    for name, other in (("tester", "coder"), ("coder", "tester")):
        lines = (st.text(env.soul_md(name)) or "").lower().splitlines()
        require(R, any(other in ln and ("lead" in ln or "report" in ln) for ln in lines),
                "after the move %s's Team block has no Lead/Reports line naming %s" % (name, other))


def check_req_008(load, env, monkeypatch):
    R = "REQ-008"
    t = _team(env, monkeypatch)
    surface = load()
    surface.run("build")
    for case, needle in (({"default": "coder", "coder": "default"}, "cycle"), ({"coder": "ghost"}, "ghost")):
        members = [dict(m) for m in t["members"]]
        for m in members:
            if m["profile"] in case:
                m["reports_to"] = case[m["profile"]]
        st.team(env, members, profiles=False)
        st.brick(env, "identity", "# Identity\nYou are a new assistant %s.\n" % st.token("id"))
        before = st.snapshot(env.hermes, skip=("logs",))
        result = surface.run("build")
        require(R, st.snapshot(env.hermes, skip=("logs",)) == before, "a team.yaml with a bad reports_to (%s) still wrote files" % needle)
        require(R, result.rc != 0 or result.lines(needle), "a refused team.yaml (%s) was not reported" % needle)


def check_req_009(load, env, monkeypatch):
    R = "REQ-009"
    t = _team(env, monkeypatch, remote=False)
    hand = "Writes the code by hand-picked rules %s" % st.token("hand")
    st.profile(env, "coder", meta={"description": hand, "description_auto": False})
    st.profile(env, "researcher", meta={"description": "an LLM guess", "description_auto": True})
    surface = load()
    surface.run("build")

    def described(name):
        path = env.profile(name) / "profile.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None
        return str((data or {}).get("description") or "").strip()

    require(R, described("tester") == t["role"]["tester"], "tester's profile.yaml description did not become its role")
    require(R, described("researcher") == t["role"]["researcher"],
            "an auto-generated description was not replaced by the role")
    require(R, described("coder") == hand, "a hand-written profile.yaml description was overwritten")
    role2 = st.token("role2")
    st.team(env, [dict(m, role=role2) if m["profile"] == "tester" else m for m in t["members"]], profiles=False)
    surface.run("build")
    require(R, described("tester") == role2, "a changed role did not replace the description the composer wrote")
    require(R, described("coder") == hand, "a hand-written profile.yaml description was overwritten")
    result = surface.run("doctor")
    require(R, result.lines("coder", "description") or result.lines("coder", "mismatch"),
            "doctor does not report coder's hand-written description as a mismatch")
