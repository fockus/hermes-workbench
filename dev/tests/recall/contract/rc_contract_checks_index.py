"""Checks REQ-001..004: what gets indexed (sessions, banks, wikis, summaries, attachments) and with
which provenance. Each ``check_req_NNN(product, env, monkeypatch)`` raises ``REQ-NNN violated: ``."""

from __future__ import annotations

import re
import time
from pathlib import Path

import rc_contract_fixtures as fx
from rc_contract_harness import eventually, require
from rc_contract_plugin import SUMMARY_TEXT, loaded
from rc_contract_service import query, running

DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _turn(session_id: str, project_id: str | None, *pairs: tuple[str, str]) -> dict:
    return {"profile": "default", "session_id": session_id, "project_id": project_id,
            "messages": [{"role": role, "text": text, "ts": time.time()} for role, text in pairs]}


def check_req_001(product, env, monkeypatch):
    r = "REQ-001"
    shop = fx.project(env, "shop")
    fx.write(shop.bank / "notes" / "retries.md", "# Retries\n\nretries use exponential backoff with jitter\n")
    fx.write(fx.shared_wiki(env) / "wiki" / "glossary.md", "# Glossary\n\nnarwhal means a deployment freeze\n")
    fx.write(fx.shared_wiki(env) / "raw" / "imports" / "brief.md", "# Brief\n\nthe pangolin intake brief\n")
    fx.add_session(env, "s-001t", [("user", "list the zoo enclosures"), ("tool", "tool output mentions tamarin")])
    with running(product, env) as svc:
        code, _ = svc.post("/v1/index/turn", _turn("s-001", "shop", ("user", "which ocelot queue do we use"),
                                                    ("assistant", "we route payouts through the ocelot queue")))
        require(r, code == 202, "POST /v1/index/turn answered %r" % code)
        user = svc.find("which ocelot queue", "which ocelot", "project", "shop")
        reply = svc.find("ocelot payouts", "payouts", "project", "shop")
        note = svc.find("exponential backoff", "exponential", "project", "shop")
        page = svc.find("narwhal deployment freeze", "narwhal", "project", "shop")
        raw = svc.find("pangolin intake brief", "pangolin", "project", "shop")
        listed = svc.find("zoo enclosures", "s-001t")
        tool = [h for h in svc.hits("tamarin") if h.get("ref") == "s-001t" and "tamarin" in str(h.get("fragment"))]
    for hit, what in ((user, "the user message"), (reply, "the final agent reply")):
        require(r, hit and hit.get("source") == "session" and hit.get("ref") == "s-001",
                "%s of session s-001 is not a `session` hit with its session id: %r" % (what, hit))
        require(r, hit.get("scope") == "project:shop", "%s is not labelled with its project: %r" % (what, hit))
    require(r, note and note.get("source") == "memory_bank" and str(note.get("ref", "")).endswith("retries.md"),
            "the project bank file is not a `memory_bank` hit with its path: %r" % note)
    require(r, note.get("scope") == "project:shop" and isinstance(note.get("lines"), list)
            and len(note["lines"]) == 2, "the bank hit lacks its scope or line range: %r" % note)
    require(r, page and page.get("source") == "wiki" and page.get("scope") == "wiki:shared",
            "the shared LLM Wiki page is not a `wiki` hit of scope wiki:shared: %r" % page)
    require(r, raw and raw.get("source") == "wiki", "a raw/ text source of the wiki is not a `wiki` hit: %r" % raw)
    require(r, listed and not tool, "a tool message of session s-001t was indexed (user turn %r, tool hits %r)"
            % (listed, tool))
    rows = query(env, "SELECT kind, ref, project_id, machine FROM sources")
    shop_rows = [row for row in rows if row[2] == "shop"]
    require(r, shop_rows and all(row[3] for row in shop_rows),
            "sources of the bot index do not carry project and machine labels: %r" % rows)
    headers = [h for (h,) in query(env, "SELECT header FROM chunks")]
    require(r, headers and all(DATE.search(h or "") for h in headers),
            "chunk headers do not carry the date: %r" % headers[:3])


def check_req_002(product, env, monkeypatch):
    r = "REQ-002"
    fx.add_session(env, "s-002", [("user", "how should retries work"), ("assistant", "use exponential backoff")])
    with loaded(product, env) as (surface, fake):
        surface.reply("s-002", "how should retries work", "use exponential backoff")
        surface.fire("on_session_finalize", session_id="s-002", platform="cli")
        posts = eventually(lambda: fake.posts("/v1/index/session-end"), 5)
        calls = list(surface.ctx.llm.calls)
    require(r, calls, "the session summary was not written by the auxiliary model (ctx.llm)")
    require(r, calls[0].get("task") in surface.ctx.aux_tasks,
            "the summary did not name an auxiliary task the plugin registered: task=%r" % calls[0].get("task"))
    require(r, posts and (posts[0]["body"] or {}).get("session_id") == "s-002"
            and SUMMARY_TEXT in str((posts[0]["body"] or {}).get("summary")),
            "the model's summary was not posted to /v1/index/session-end: %r" % posts)
    with running(product, env) as svc:
        code, _ = svc.post("/v1/index/session-end", {"profile": "default", "session_id": "s-002b",
                                                     "summary": "the axolotl rollout waits for QA"})
        require(r, code == 202, "POST /v1/index/session-end answered %r" % code)
        hit = svc.find("axolotl rollout", "axolotl")
    require(r, hit and hit.get("source") == "session_summary" and hit.get("ref") == "s-002b",
            "the stored session summary is not searchable as `session_summary` of its session: %r" % hit)


def check_req_003(product, env, monkeypatch):
    r = "REQ-003"
    with running(product, env) as svc:
        code, _ = svc.post("/v1/index/compaction", {"profile": "default", "session_id": "s-003",
                                                    "summary": fx.COMPACTION_SUMMARY})
        require(r, code == 202, "POST /v1/index/compaction answered %r" % code)
        hit = svc.find("quokka billing ledger", "quokka")
    require(r, hit and hit.get("source") == "compaction" and hit.get("ref") == "s-003",
            "the compaction summary is not indexed as `compaction` of its session: %r" % hit)
    fx.add_session(env, "s-003", [("user", "start the migration")], summary=fx.COMPACTION_SUMMARY, ended=False)
    with loaded(product, env) as (surface, fake):
        surface.fire("post_compaction", session_id="s-003", old_session_id="", kind="auto", reason="threshold",
                     before_tokens=9000, after_tokens=900, messages_removed=12)
        posts = eventually(lambda: fake.posts("/v1/index/compaction"), 5)
    require(r, posts and (posts[0]["body"] or {}).get("session_id") == "s-003"
            and "quokka" in str((posts[0]["body"] or {}).get("summary")),
            "the plugin did not post the Hermes compaction summary of s-003: %r" % posts)


def _wiki_root(line: str) -> Path | None:
    parts = line.split("|")
    return Path(parts[1]).resolve() if len(parts) > 1 and parts[1] else None


def check_req_004(product, env, monkeypatch):
    r = "REQ-004"
    shop = fx.project(env, "shop")
    shared = fx.shared_wiki(env)
    runtime = fx.wiki_runtime(env)
    data = b"%PDF-1.4 fake spec of the shop checkout\n"
    pdf = fx.write(env.hermes_home / "cache" / "documents" / "doc_0a1b2c3d4e5f_spec.pdf", data)
    note = ("[The user sent a document: 'spec.pdf'. It is saved at: %s. Its text is not inlined here "
            "(it's a binary format such as PDF or DOCX).]\nplease keep this spec" % pdf)
    with loaded(product, env, cwd=shop.folder, wiki_runtime_root=str(runtime)) as (surface, _fake):
        surface.turn("s-004", note, first=True)
        surface.reply("s-004", note, "saved")
        landed = eventually(lambda: [p for p in (shop.wiki / "raw").rglob("*")
                                     if p.is_file() and p.read_bytes() == data], 8)
        converted = eventually(lambda: any(p.suffix == ".md" for p in (shop.wiki / "raw").rglob("*") if p.is_file()), 8)
        listed = eventually(lambda: any("status: unreviewed" in p.read_text()
                                        for p in (shop.wiki / "wiki").rglob("*.md")), 8)
    calls = fx.wiki_calls(runtime)
    roots = {(line.split("|")[0], _wiki_root(line)) for line in calls}
    require(r, landed, "the attached PDF did not reach raw/ of the shop wiki (calls %r)" % calls)
    require(r, ("ingest", shop.wiki.resolve()) in roots, "llm-wiki `ingest` was not run on the shop wiki: %r" % calls)
    require(r, converted, "the PDF was not converted to Markdown: %r" % calls)
    require(r, listed, "no unreviewed inventory entry in the shop wiki: %r" % calls)
    require(r, not any(p.read_bytes() == data for p in (shared / "raw").rglob("*") if p.is_file()),
            "the attachment went to the shared wiki instead of the current scope's")
