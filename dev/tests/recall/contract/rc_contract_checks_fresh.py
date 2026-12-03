"""Checks REQ-013..015, 022, 023: freshness without a watcher (turn posts, hash reconciliation,
catch-up at start) and forgetting deleted sessions and files."""

from __future__ import annotations

import time

import rc_contract_fixtures as fx
from rc_contract_harness import eventually, require
from rc_contract_plugin import loaded
from rc_contract_service import FakeEmbedder, query, running

GECKO_Q, GECKO_A = "which gecko build do we ship", "we ship gecko build seven"


def _says(messages, role: str, text: str) -> bool:
    return any(isinstance(m, dict) and m.get("role") == role and text in str(m.get("text")) for m in messages or [])


def check_req_013(product, env, monkeypatch):
    r = "REQ-013"
    with loaded(product, env) as (surface, fake):
        fake.delay["/v1/index/turn"] = 2.0
        start = time.perf_counter()
        surface.reply("s-013", GECKO_Q, GECKO_A)
        took = time.perf_counter() - start
        posts = eventually(lambda: fake.posts("/v1/index/turn"), 5)
    require(r, took <= 0.5, "post_llm_call waited %.2f s for the index call instead of running it in the background" % took)
    messages = (posts[0]["body"] or {}).get("messages") if posts else None
    require(r, _says(messages, "user", GECKO_Q) and _says(messages, "assistant", GECKO_A),
            "the turn's user message and reply were not posted to /v1/index/turn: %r" % posts)
    with running(product, env) as svc:
        start = time.perf_counter()
        code, out = svc.post("/v1/index/turn", {"profile": "default", "session_id": "s-013", "project_id": None,
                                                "messages": [{"role": "user", "text": GECKO_Q, "ts": time.time()}]})
        took = time.perf_counter() - start
        hit = svc.find("gecko build", "gecko")
    require(r, code == 202 and isinstance(out, dict) and out.get("queued", 0) >= 1 and took <= 1.0,
            "POST /v1/index/turn did not queue the turn (%r %r, %.2f s)" % (code, out, took))
    require(r, hit and hit.get("ref") == "s-013", "the queued turn never became searchable")


def check_req_014(product, env, monkeypatch):
    r = "REQ-014"
    bank = fx.general_bank(env)
    fx.write(bank / "note.md", "# Note\n\nthe heron release ships on monday\n")
    fx.write(bank / "other.md", "# Other\n\nthe stable lynx guide stays unchanged\n")
    embedder = FakeEmbedder()
    with running(product, env, embedder=embedder) as svc:
        require(r, svc.find("heron release", "heron") and svc.find("lynx guide", "lynx"), "bank files were not indexed")
        fx.write(bank / "note.md", "# Note\n\nthe egret release ships on friday\n")
        mark = len(embedder.documents)
        env.clock.advance(301)
        hit = svc.find("egret release", "egret")
    fresh = embedder.documents[mark:]
    require(r, hit and str(hit.get("ref")).endswith("note.md"),
            "a search 5 minutes after the last reconciliation did not pick up the edited file")
    require(r, sum("egret" in t for t in fresh) == 1, "the changed chunk was not embedded exactly once: %r" % fresh)
    require(r, not any("lynx" in t for t in fresh), "an unchanged file was re-embedded: %r" % fresh)


def check_req_015(product, env, monkeypatch):
    r = "REQ-015"
    bank = fx.general_bank(env)
    fx.write(bank / "plan.md", "# Plan\n\nthe bison migration is planned\n")
    fx.add_session(env, "s-015a", [("user", "start the bison migration"), ("assistant", "bison migration started")],
                   summary=fx.COMPACTION_SUMMARY)
    with running(product, env) as svc:
        require(r, svc.find("bison migration", "s-015a"), "a session ended before the start was not indexed")
    fx.add_session(env, "s-015b", [("user", "the caribou export runs nightly"), ("assistant", "caribou export confirmed")])
    fx.write(bank / "plan.md", "# Plan\n\nthe moose migration replaced the old plan\n")
    fx.append_messages(env, "s-015a", [("user", "the yak backfill resumed")])
    fx.append_messages(env, "s-015a", [("assistant", "second summary: the gnu cutover is next")], summary=True)
    with running(product, env) as svc:
        session = svc.find("caribou export", "s-015b")
        edited = svc.find("moose migration", "moose")
        resumed = svc.find("yak backfill", "yak backfill")
        second = svc.find("gnu cutover", "gnu cutover")
    require(r, session and session.get("source") == "session",
            "a session that ended while the service was down was not indexed at start")
    require(r, edited, "a bank file changed while the service was down was not indexed at start")
    require(r, resumed and resumed.get("ref") == "s-015a", "a message added to an indexed session while the service was down was not indexed at start")
    require(r, second and second.get("source") == "compaction" and second.get("ref") == "s-015a",
            "a second compaction summary written while the service was down was not indexed at start: %r" % second)


def check_req_022(product, env, monkeypatch):
    r = "REQ-022"
    with running(product, env) as svc:
        svc.post("/v1/index/turn", {"profile": "default", "session_id": "s-del", "project_id": None, "messages": [
            {"role": "user", "text": "the marmot plan is private", "ts": time.time()}]})
        svc.post("/v1/index/session-end", {"profile": "default", "session_id": "s-del",
                                           "summary": "summary of the marmot plan"})
        svc.post("/v1/index/turn", {"profile": "default", "session_id": "s-keep", "project_id": None, "messages": [
            {"role": "user", "text": "the badger plan is shared", "ts": time.time()}]})
        svc.post("/v1/index/session-end", {"profile": "default", "session_id": "s-keep",
                                           "summary": "summary of the badger plan"})
        require(r, svc.find("marmot plan", "summary of the marmot") and svc.find("badger plan", "summary of the badger"),
                "the sessions and their summaries were not indexed")
        code, out = svc.call("DELETE", "/v1/sessions/s-del?profile=default")
        left = [h for h in svc.hits("marmot plan summary private") if h.get("ref") == "s-del"]
        kept = (svc.find("badger plan is shared", "the badger plan is shared")
                and svc.find("summary of the badger", "summary of the badger"))
    require(r, code == 200 and isinstance(out, dict) and out.get("removed", 0) >= 1,
            "DELETE /v1/sessions/s-del answered %r %r" % (code, out))
    require(r, not left, "chunks of the deleted session or its summary are still returned: %r" % left)
    require(r, not query(env, "SELECT id FROM sources WHERE ref = ?", ("s-del",)), "sources of s-del remain in the index")
    require(r, kept and len(query(env, "SELECT id FROM sources WHERE ref = ?", ("s-keep",))) >= 2,
            "deleting s-del also removed the session or the summary of s-keep")
    with loaded(product, env) as (surface, fake):
        surface.fire("on_session_delete", session_id="s-del", reason="delete", profile="default")
        sent = eventually(lambda: [q for q in fake.requests if q["method"] == "DELETE"], 5)
    require(r, sent and sent[0]["path"] == "/v1/sessions/s-del" and "profile=default" in sent[0]["query"],
            "on_session_delete was not forwarded to DELETE /v1/sessions/{id}: %r" % sent)


def check_req_023(product, env, monkeypatch):
    r = "REQ-023"
    bank = fx.general_bank(env)
    fx.write(bank / "a.md", "# A\n\nthe falcon draft\n")
    fx.write(bank / "b.md", "# B\n\nthe condor draft\n")
    with running(product, env) as svc:
        require(r, svc.find("falcon draft", "falcon") and svc.find("condor draft", "condor"), "bank files not indexed")
        (bank / "a.md").unlink()
        (bank / "b.md").rename(bank / "c.md")
        env.clock.advance(301)

        def pruned():
            refs = [str(h.get("ref")) for h in svc.hits("falcon condor draft")]
            return (not any(ref.endswith(("/a.md", "/b.md")) or ref in ("a.md", "b.md") for ref in refs)
                    and any(ref.endswith("c.md") for ref in refs))
        done = eventually(pruned, 8)
    require(r, done, "chunks of a deleted or renamed bank file survived the reconciliation")
