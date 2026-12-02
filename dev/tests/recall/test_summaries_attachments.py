"""hermes-recall session summaries and attachment ingest (spec Task 9; REQ-002, REQ-003, REQ-004, REQ-024): the
plugin on a fake context with a fake ``ctx.llm`` and a fake llm-wiki runtime, and on the real service."""

# ruff: noqa: F401, F811 -- fixtures imported from rc_summary_fakes are used by name

import json
import os
import threading
import time

import pytest
from rc_plugin_fakes import SECRET, serving
from rc_summary_fakes import ANSWER, MAIN, docs, finalize, home, ingest, main_route, note, registered, runtime
from rc_trigger_fakes import (COMPACTION, LlmCtx, break_runtime, eventually, fire, hits_of, service_ready, wiki_calls)
from rc_world import add_session, msg, project, wiki, write

from recall.plugin import attachments, register, summaries
from recall.plugin.client import Client

# -- session summaries ---------------------------------------------------------------------------------------


def test_the_registered_task_asks_for_effort_low_and_complete_names_the_main_model_explicitly(home):
    add_session(home, "s-1", [msg("user", "how should retries work"), msg("assistant", "use exponential backoff")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        finalize(ctx, "s-1")
        eventually(lambda: fake.posts("/v1/index/session-end"))
    entry = ctx.aux_tasks[summaries.AUX_TASK]
    assert entry["defaults"]["reasoning_effort"] == "low"
    (call,) = ctx.llm.calls
    assert call["task"] == summaries.AUX_TASK and (call["provider"], call["model"]) == MAIN
    assert not {"agent_id", "profile"} & set(call)
    assert "how should retries work" in json.dumps(call["messages"])


def test_a_session_summary_is_posted_once_and_a_second_finalize_posts_nothing(home):
    add_session(home, "s-1", [msg("user", "how should retries work"), msg("assistant", "use backoff")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        finalize(ctx, "s-1")
        (post,) = eventually(lambda: fake.posts("/v1/index/session-end"))
        finalize(ctx, "s-1")
        time.sleep(0.3)
    assert post["body"] == {"profile": "default", "session_id": "s-1", "summary": ANSWER}
    assert len(fake.posts("/v1/index/session-end")) == 1 and len(ctx.llm.calls) == 1


def test_a_secret_reaches_neither_the_model_nor_the_service_and_one_in_the_answer_is_masked(home):
    add_session(home, "s-1", [msg("user", "my key is %s" % SECRET), msg("assistant", "noted")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        ctx.answer = "the key %s was stored" % SECRET
        finalize(ctx, "s-1")
        (post,) = eventually(lambda: fake.posts("/v1/index/session-end"))
    assert SECRET not in json.dumps(ctx.llm.calls) and SECRET not in json.dumps(fake.requests)
    assert post["body"]["summary"] == "the key [REDACTED] was stored"


def test_the_transcript_is_capped_keeping_its_tail(home):
    add_session(home, "s-1", [msg("user", "FIRST " + "a" * 20000), msg("assistant", "the tail marker")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        finalize(ctx, "s-1")
        eventually(lambda: fake.posts("/v1/index/session-end"))
    sent = ctx.llm.calls[0]["messages"][-1]["content"]
    assert len(sent) <= summaries.MAX_CHARS and sent.endswith("the tail marker") and "FIRST" not in sent


@pytest.mark.parametrize("answer", ["", "   "])
def test_an_empty_transcript_or_an_empty_answer_posts_nothing(home, answer):
    add_session(home, "s-empty", [])
    add_session(home, "s-1", [msg("user", "hello there")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        ctx.answer = answer
        finalize(ctx, "s-empty")
        finalize(ctx, "s-1")
        time.sleep(0.3)
    assert fake.requests == [] and len(ctx.llm.calls) == 1


def test_a_failing_model_or_service_raises_nothing_and_the_session_may_be_summarised_later(home):
    add_session(home, "s-1", [msg("user", "hello there")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        ctx.llm.complete = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("model down"))
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
        fake.reply = (503, {"error": "recall_unavailable"})
        ctx.llm.complete = lambda *a, **kw: type("R", (), {"text": ANSWER, "provider": MAIN[0], "model": MAIN[1]})()
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
        fake.reply = None
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
    assert [r["path"] for r in fake.requests] == ["/v1/index/session-end"] * 2


def test_without_a_host_redactor_nothing_is_sent_to_the_model(home):
    add_session(home, "s-1", [msg("user", "hello there")])
    with serving() as fake:
        ctx = registered(fake.url, home)
        ctx.redact_text = None
        summaries.summarize_session(ctx, Client(fake.url), "default", home, "s-1")
    assert ctx.llm.calls == [] and fake.requests == []


def test_the_hermes_compaction_summary_is_redacted_and_posted_as_a_compaction(home):
    add_session(home, "s-1", [msg("user", "start")], compaction=COMPACTION + "key " + SECRET, ended=False)
    with serving() as fake:
        ctx = registered(fake.url, home)
        fire(ctx, "post_compaction", session_id="s-1", old_session_id="", kind="auto")
        (post,) = eventually(lambda: fake.posts("/v1/index/compaction"))
    assert post["body"]["session_id"] == "s-1" and "quokka" in post["body"]["summary"]
    assert SECRET not in json.dumps(fake.requests)


def test_a_compaction_summary_for_an_unavailable_service_raises_nothing(home):
    add_session(home, "s-1", [msg("user", "start")], compaction=COMPACTION, ended=False)
    summaries.post_compaction_summary(LlmCtx("http://127.0.0.1:1", home), Client("http://127.0.0.1:1"), "default",
                                      home, "s-1")


def test_a_registration_failure_of_the_auxiliary_task_does_not_stop_the_plugin(home):
    ctx = LlmCtx("http://127.0.0.1:1", home.parent / "work")
    ctx.register_auxiliary_task = None
    register(ctx)
    assert "recall_search" in ctx.tools


def test_summaries_and_compaction_summaries_are_searchable_on_the_real_service(home):
    from hermes_recall.server import create_server
    from rc_search_corpus import FakeEmbedder

    add_session(home, "s-end", [msg("user", "how is the axolotl rollout going")])
    add_session(home, "s-cmp", [msg("user", "start")], compaction=COMPACTION, ended=False)
    server = create_server(home, port=0, embedder=FakeEmbedder())
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        url = "http://127.0.0.1:%d" % server.server_address[1]
        ctx = registered(url, home)
        ctx.answer = "the axolotl rollout waits for QA"
        assert eventually(lambda: service_ready(url))
        finalize(ctx, "s-end")
        fire(ctx, "post_compaction", session_id="s-cmp", old_session_id="", kind="auto")
        ended = eventually(lambda: _hit(url, "axolotl rollout", "session_summary"))
        compacted = eventually(lambda: _hit(url, "quokka billing ledger", "compaction"))
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert ended and ended["ref"] == "s-end" and compacted and compacted["ref"] == "s-cmp"


def _hit(url, query, source):
    return next((h for h in hits_of(url, query) if h["source"] == source), None)


# -- attachments ---------------------------------------------------------------------------------------------


def test_a_pdf_note_lands_in_the_project_wiki_ingested_then_converted_and_the_shared_wiki_stays_untouched(
        home, docs, runtime):
    shop, shared = project(home, home.parent / "work", "shop"), wiki(home / "llm-wiki")
    pdf = write(docs / "doc_0a1b2c3d4e5f_spec.pdf", b"%PDF-1.4 fake spec")
    with serving() as fake:
        ctx = registered(fake.url, home, cwd=shop.folder, wiki_runtime_root=str(runtime))
        fire(ctx, "pre_llm_call", session_id="s", user_message=note(pdf), is_first_turn=False)
        converted = eventually(lambda: (shop.wiki / "raw" / "imports" / "doc_0a1b2c3d4e5f_spec.pdf.md").exists())
    verbs = [line.split("|")[0] for line in wiki_calls(runtime)]
    assert converted and verbs == ["ingest", "convert"]
    assert all(line.split("|")[1] == str(shop.wiki) for line in wiki_calls(runtime))
    assert (shop.wiki / "raw" / "imports" / "doc_0a1b2c3d4e5f_spec.pdf").read_bytes() == b"%PDF-1.4 fake spec"
    assert not list((shared / "raw").rglob("*.pdf"))


def test_a_text_attachment_without_a_project_goes_to_the_shared_wiki_and_is_not_converted(home, docs, runtime):
    shared = wiki(home / "llm-wiki")
    txt = write(docs / "doc_1_notes.txt", "plain notes")
    ingest(LlmCtx("http://127.0.0.1:1", home, wiki_runtime_root=str(runtime)), note(txt, "notes.txt"), home)
    assert [line.split("|")[:2] for line in wiki_calls(runtime)] == [["ingest", str(shared)]]
    assert (shared / "raw" / "imports" / "doc_1_notes.txt").exists()


def test_a_path_outside_the_document_cache_is_never_passed_to_the_cli(home, docs, runtime, tmp_path):
    wiki(home / "llm-wiki")
    outside = write(tmp_path / "outside.txt", "secret")
    docs.mkdir(parents=True)
    (docs / "link.txt").symlink_to(outside)
    ctx = LlmCtx("http://127.0.0.1:1", home, wiki_runtime_root=str(runtime))
    for path in ("/etc/hosts", "%s/../../outside.txt" % docs, str(docs / "link.txt"), str(docs / "missing.txt"),
                 "relative/doc.txt", "/tmp/x\x00y"):
        ingest(ctx, note(path), home)
    assert wiki_calls(runtime) == [] and not list((home / "llm-wiki" / "raw").rglob("*.txt"))


def test_a_document_is_ingested_once_per_process(home, docs, runtime):
    wiki(home / "llm-wiki")
    txt = write(docs / "doc_2_once.txt", "once")
    ctx = LlmCtx("http://127.0.0.1:1", home, wiki_runtime_root=str(runtime))
    ingest(ctx, note(txt) + note(txt), home)
    ingest(ctx, note(txt), home)
    assert len(wiki_calls(runtime)) == 1


def test_no_runtime_configured_or_installed_does_nothing(home, docs, tmp_path):
    txt = write(docs / "doc_3_none.txt", "x")
    wiki(home / "llm-wiki")
    ingest(LlmCtx("http://127.0.0.1:1", home), note(txt), home)
    ingest(LlmCtx("http://127.0.0.1:1", home, wiki_runtime_root=str(tmp_path / "gone")), note(txt), home)
    assert not list((home / "llm-wiki" / "raw").rglob("*.txt"))


def test_a_cli_that_exits_non_zero_or_a_wiki_that_does_not_exist_raises_nothing(home, docs, runtime):
    broken, missing = write(docs / "doc_4_a.pdf", b"%PDF"), write(docs / "doc_5_b.txt", "b")
    ctx = LlmCtx("http://127.0.0.1:1", home, wiki_runtime_root=str(runtime))
    ingest(ctx, note(missing), home)  # no shared wiki folder yet: nothing is created, nothing runs
    assert wiki_calls(runtime) == [] and not (home / "llm-wiki").exists()
    wiki(home / "llm-wiki")
    break_runtime(runtime)
    ingest(ctx, note(broken), home)  # ingest fails: no convert
    assert [line.split("|")[0] for line in wiki_calls(runtime)] == ["ingest"]


def test_a_runtime_that_cannot_be_executed_raises_nothing(home, docs, runtime):
    wiki(home / "llm-wiki")
    txt = write(docs / "doc_8_perm.txt", "x")
    (runtime / ".venv" / "bin" / "python").chmod(0o644)
    ingest(LlmCtx("http://127.0.0.1:1", home, wiki_runtime_root=str(runtime)), note(txt), home)
    assert wiki_calls(runtime) == []


def test_a_project_slug_that_is_a_path_is_not_a_wiki_root(home, docs, runtime):
    txt = write(docs / "doc_6_slug.txt", "x")
    ingest(LlmCtx("http://127.0.0.1:1", home, wiki_runtime_root=str(runtime)), note(txt), home,
           {"kind": "project", "project_id": "../escape"})
    assert wiki_calls(runtime) == [] and not os.path.exists(home.parent / "escape")


def test_the_cli_runs_without_a_shell_and_without_the_plugin_environment_secrets(home, docs, runtime, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    wiki(home / "llm-wiki")
    txt = write(docs / "doc_7_env.txt", "x")
    seen = {}
    real = attachments.subprocess.run

    def spy(args, **kw):
        seen.update(args=args, env=kw.get("env"), shell=kw.get("shell"), timeout=kw.get("timeout"))
        return real(args, **kw)

    monkeypatch.setattr(attachments.subprocess, "run", spy)
    ingest(LlmCtx("http://127.0.0.1:1", home, wiki_runtime_root=str(runtime)), note(txt), home)
    assert isinstance(seen["args"], list) and not seen["shell"] and seen["timeout"] == 120
    assert "OPENAI_API_KEY" not in seen["env"]
