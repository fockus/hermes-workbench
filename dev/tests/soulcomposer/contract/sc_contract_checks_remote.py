"""Checks REQ-017..019 (pull, push, host-local build), scenario 6."""

from __future__ import annotations

import subprocess

import sc_contract_fakes as fakes
import sc_contract_store as st
from sc_contract_harness import require, set_host


def _git(cwd, *args) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, stdin=subprocess.DEVNULL)


def _commit(repo, name: str, text: str) -> None:
    (repo / "bricks" / ("%s.md" % name)).write_text(text, encoding="utf-8")
    _git(repo, "commit", "-qam", "edit %s" % name)


def check_req_017(load, env, monkeypatch):
    R = "REQ-017"
    st.basic(env, monkeypatch)
    origin, upstream = env.root / "origin.git", env.root / "upstream"
    _git(env.root, "init", "-q", "--bare", str(origin))
    _git(env.soul, "init", "-q")
    _git(env.soul, "add", "-A")
    _git(env.soul, "commit", "-qm", "bricks")
    _git(env.soul, "remote", "add", "origin", str(origin))
    _git(env.soul, "push", "-q", "-u", "origin", "HEAD:main")
    _git(env.soul, "branch", "-q", "--set-upstream-to=origin/main")
    _git(env.root, "clone", "-q", str(origin), str(upstream))
    surface = load()
    surface.run("build")
    fresh = st.token("pulled")
    _commit(upstream, "identity", "# Identity\nYou are a pulled assistant %s.\n" % fresh)
    _git(upstream, "push", "-q", "origin", "HEAD:main")
    surface.run("pull")
    require(R, fresh in (st.text(env.soul_md("default")) or ""),
            "`hermes soul pull` did not update the bricks from the remote and rebuild")
    _commit(env.soul, "identity", "# Identity\nA local change.\n")
    _commit(upstream, "identity", "# Identity\nA conflicting remote change.\n")
    _git(upstream, "push", "-q", "origin", "HEAD:main")
    stamps = [st.stamp(env.soul_md(n)) for n in ("default", "coder")]
    result = surface.run("pull")
    require(R, [st.stamp(env.soul_md(n)) for n in ("default", "coder")] == stamps,
            "a pull that cannot fast-forward still built a SOUL.md")
    require(R, result.rc != 0 or result.lines("pull") or result.lines("conflict"),
            "a pull that cannot fast-forward gave no warning")


def _tree(root) -> dict:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()} \
        if root.is_dir() else {}


def check_req_018(load, env, monkeypatch):
    R = "REQ-018"
    t = st.basic(env, monkeypatch)
    remote_soul = env.remote / ".hermes" / "soul"
    (remote_soul / "bricks").mkdir(parents=True)
    (remote_soul / "bricks" / "identity.md").write_text("# Identity\nThe old remote identity.\n", encoding="utf-8")
    (remote_soul / "OLD_MARKER").write_text("old store\n", encoding="utf-8")
    old = _tree(remote_soul)
    surface = load()
    (env.root / "ssh.drop").write_text("", encoding="utf-8")
    result = surface.run("push", "vps")
    require(R, _tree(remote_soul) == old, "a push that lost its connection changed the remote's bricks")
    require(R, fakes.connections(env.root) == 1, "the push opened %d SSH connections, not one"
            % fakes.connections(env.root))
    require(R, result.rc != 0 or result.lines("vps"), "a failed push gave no warning")
    for name in ("ssh.drop", "ssh.dropped", "calls.jsonl"):
        (env.root / name).unlink(missing_ok=True)
    (env.root / "build.fail").write_text("", encoding="utf-8")
    result = surface.run("push", "vps")
    require(R, result.rc != 0 and _tree(remote_soul) == old,
            "a push whose remote build failed did not leave the old bricks (rc %s)" % result.rc)
    for name in ("build.fail", "calls.jsonl"):
        (env.root / name).unlink(missing_ok=True)
    result = surface.run("push", "vps")
    now = _tree(remote_soul)
    local = {k: v for k, v in _tree(env.soul).items() if not k.startswith((".git/", ".cache/"))}
    require(R, all(now.get(k) == v for k, v in local.items()),
            "a completed push did not copy the whole store (missing or different: %s)"
            % sorted(k for k, v in local.items() if now.get(k) != v)[:5])
    require(R, any("vps" in " ".join(c["argv"]) for c in fakes.calls(env.root, "ssh", "scp", "rsync")
                   if not c.get("ctl")), "the push did not connect to the host vps")
    require(R, t["identity"] in now.get("bricks/identity.md", b"").decode() and "OLD_MARKER" not in now,
            "a completed push did not put the new brick folder in place of the old one (%s)" % result.text[-300:])
    require(R, not (env.remote / ".hermes" / "soul.new").exists(), "a completed push left the temporary folder")
    require(R, any(c["argv"][:2] == ["soul", "build"] and c["home"] == str(env.remote)
                   for c in fakes.calls(env.root, "hermes")), "a completed push did not run the build on the host")
    require(R, fakes.connections(env.root) == 1, "the push opened %d SSH connections, not one"
            % fakes.connections(env.root))


def check_req_019(load, env, monkeypatch):
    R = "REQ-019"
    set_host(monkeypatch, "vps")
    st.basic(env, monkeypatch)
    recipe = ["identity", "team"]
    st.team(env, [st.member("default", "lead", "planning", recipe, host="mac"),
                  st.member("coder", "coder", "code", recipe, "default", host="mac"),
                  st.member("vbot", "ops", "servers", recipe, "default", host="vps"),
                  st.member("vtester", "tester", "server tests", recipe, "vbot", host="vps")], profiles=False)
    for name in ("coder", "vbot", "vtester"):
        st.profile(env, name)
    load().run("build")
    require(R, all(st.header_hash(st.read(env.soul_md(n))) for n in ("vbot", "vtester")),
            "the members whose host is this machine were not built")
    require(R, st.read(env.soul_md("default")) is None and st.read(env.soul_md("coder")) is None,
            "a member of another machine was built here")
    vbot = st.text(env.soul_md("vbot")) or ""
    require(R, "@mac/coder" in vbot and ("@mac/default" in vbot or "@mac/hermes" in vbot),
            "the Team block does not address the other machine's members as @mac/<profile>")
