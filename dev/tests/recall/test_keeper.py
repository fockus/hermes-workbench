"""The memory keeper of the recall plugin: files on disk and the plugin's own code; only the two models are fakes."""

import json
import time
from types import SimpleNamespace

import pytest
from rc_plugin_fakes import SECRET, FakeCtx, make_projects_db

from recall.plugin.client import Unavailable
from recall.plugin.keeper import cards, distill, judge, run
from recall.plugin.keeper.tool import CardTool

QUOTE = "we keep one process because WAL locks"


class Llm:
    """Answers by task: ``extract`` and ``judge`` are lists of dicts (or exceptions), the last one repeats."""

    def __init__(self, extract=(), judge=()):
        self.answers, self.prompts = {distill.TASK: list(extract), judge_task: list(judge)}, []

    def complete(self, messages, *, task, **_kw):
        self.prompts.append((task, messages[0]["content"]))
        queue = self.answers[task]
        answer = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(text="```json\n%s\n```" % json.dumps(answer), model="gpt-6.2-sol", provider="openai-codex")


judge_task = judge.TASK


class Service:
    def __init__(self, *sources):
        self.sources, self.asked = list(sources), []

    def changes(self, profile, marks, settled_before, limit):
        self.asked.append(dict(marks))
        return {"sources": [s for s in self.sources if marks.get(s["ref"]) != s["mark"]], "more": False,
                "sessions": [s["ref"] for s in self.sources if s["kind"] == "session"]}


def session(ref="s1", text=QUOTE, origin="cli", mark="1", project_id=None, day="2026-11-20"):
    ts = time.mktime(time.strptime(day + " 12:00", "%Y-%m-%d %H:%M"))
    return {"kind": "session", "ref": ref, "label": ref, "project_id": project_id, "origin": origin, "mark": mark, "updated_at": ts,
            "messages": [{"role": "user", "text": "why one process? " + "context " * 50, "ts": ts},
                         {"role": "assistant", "text": text, "ts": ts}]}


def proposal(title="One process for SQLite", quote=QUOTE, kind="decision", **kw):
    return {"type": kind, "title": title, "text": title + ".", "why": "WAL locks", "quote": quote, **kw}


def extracted(*found, title="SQLite talk"):
    return {"title": title, "summary": "Chose one process.", "topics": [{"title": "Locks", "summary": "WAL locks."}], "cards": list(found)}


def add(n=1, section="infra/sqlite", **kw):
    return {"n": n, "do": "add", "useful": 4, "type": "decision", "section": section, "title": "One writer process",
            "text": "SQLite has one writer process.", "why": "WAL locks", **kw}


def judged(*decisions, **kw):
    return {"sections": [{"path": "infra/sqlite", "title": "SQLite", "about": "How the databases are used."}],
            "decisions": list(decisions), **kw}


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(distill.time, "sleep", lambda _s: None)
    return tmp_path


def library(home, project=None):
    return cards.Library(cards.root(home, project))


def stored(home, card_id, section="infra", **kw):
    lib = library(home)
    lib.put(cards.Card(**{"id": card_id, "type": "decision", "title": "Old " + card_id, "text": "old text about sqlite writer",
                          "date": "2026-10-01", "section": section, **kw}))
    lib.save()


# --- the whole pass ---------------------------------------------------------------------------------

def test_a_chat_becomes_a_described_source_a_filed_card_and_a_digest(home):
    llm = Llm([extracted(proposal())], [judged(add())])

    report = run.keep(home, Service(session()), llm)

    (card,) = library(home).active()
    assert (card.id, card.section, card.type, card.why, card.date) == ("m0001", "infra/sqlite", "decision", "WAL locks", "2026-11-20")
    assert card.sources == ["2026-11-20 `s1`: «%s»" % QUOTE]
    described = distill.description_path(home, "s1").read_text()
    assert described.startswith("---\ndescribes: s1\n") and "## Locks\n\nWAL locks." in described
    contents = (cards.root(home, None) / "infra" / "sqlite" / "index.md").read_text()
    assert "recall: off" in contents and "How the databases are used." in contents and "[m0001](m0001.md)" in contents
    text = run.digest(report)
    assert "запомнил 1" in text and "• m0001 One writer process" in text and "забудь m0001" in text


def test_nothing_new_asks_no_model_and_says_nothing(home):
    llm, service = Llm([extracted(proposal())], [judged(add())]), Service(session())
    run.keep(home, service, llm)
    asked = len(llm.prompts)

    report = run.keep(home, service, llm)

    assert len(llm.prompts) == asked and run.digest(report) == ""


def test_a_card_of_a_project_chat_goes_to_the_project_memory(home):
    run.keep(home, Service(session(project_id="shop")), Llm([extracted(proposal())], [judged(add())]))

    assert [c.id for c in library(home, "shop").active()] == ["m0001"] and not library(home).cards


# --- what never becomes a candidate ------------------------------------------------------------------

@pytest.mark.parametrize("bad", [proposal(quote="words nobody said in this chat"), proposal(quote="we"), proposal(kind="gossip"),
                                 {"type": "fact"}, "text"])
def test_a_proposal_without_a_verbatim_quote_or_shape_is_dropped(home, bad):
    assert distill.distill(session(), Llm([extracted(bad)]), home) == []


def test_agents_talking_to_each_other_state_no_wishes_of_the_user(home):
    found = extracted(proposal(), proposal(kind="preference"), proposal(kind="mistake", title="Lock lost"))

    candidates = distill.distill(session(origin="subagent"), Llm([found]), home)

    assert [c["type"] for c in candidates] == ["mistake"]


def test_generated_bank_files_and_tiny_chats_are_not_read(home):
    note = {**session(ref="/b/.memory-bank/handoff/latest.md"), "kind": "memory_bank", "label": "handoff/latest.md"}
    tiny = {**session("s2"), "messages": [{"role": "user", "text": "hi", "ts": 1.0}]}
    llm = Llm()

    run.keep(home, Service(note, tiny), llm)

    assert llm.prompts == [] and set(run.State(home).marks) == {note["ref"], "s2"}


# --- what the judge may and may not do ----------------------------------------------------------------

def candidate(n=1, **kw):
    return {"type": "fact", "title": "Candidate %d" % n, "text": "text %d" % n, "why": "", "quote": "quote %d of the chat" % n,
            "date": "2026-11-20", "ref": "s1", "project_id": None, **kw}


def ruled(home, answer, *candidates):
    lib = library(home)
    out = judge.judge(list(candidates), lib, Llm(judge=[answer]), cards.next_id(home))
    return out, library(home)


def test_a_new_decision_replaces_the_old_one_which_stays_as_history(home):
    stored(home, "m0001")

    out, lib = ruled(home, judged(add(supersedes=["m0001", "m0999"])), candidate())

    old = lib.cards["m0001"]
    assert (old.status, old.superseded_by) == (cards.SUPERSEDED, "m0002") and "recall: off" in old.path.read_text()
    assert [c.id for c in lib.active()] == ["m0002"] and out.replaced[0][0].id == "m0001"


def test_a_pinned_card_is_neither_replaced_nor_rewritten(home):
    stored(home, "m0001", pinned=True)

    _, lib = ruled(home, judged(add(supersedes=["m0001"]), {"n": 2, "do": "merge", "into": "m0001", "text": "other words"}),
                   candidate(1), candidate(2))

    assert lib.cards["m0001"].status == cards.ACTIVE and lib.cards["m0001"].text == "old text about sqlite writer"
    assert ("contradicts", "m0001") in lib.cards["m0002"].links


def test_merge_keeps_the_replaced_wording_and_both_sources(home):
    stored(home, "m0001", sources=["2026-10-01 `s0`: «old quote»"])

    out, lib = ruled(home, judged({"n": 1, "do": "merge", "into": "m0001", "title": "Sharper", "text": "sharper text"}), candidate())

    card = lib.cards["m0001"]
    assert (card.title, card.text, len(card.sources)) == ("Sharper", "sharper text", 2)
    assert card.before == ["2026-10-01: old text about sqlite writer"] and out.updated[0].id == "m0001"


def test_a_reason_nobody_gave_is_not_made_up(home):
    _, lib = ruled(home, judged(add(why="useful to know")), candidate())

    assert lib.cards["m0001"].why == ""


def test_low_scores_bad_sections_and_unknown_targets_never_reach_the_files(home):
    out, lib = ruled(home, judged(add(1, useful=3), add(2, section="../../etc"), {"n": 3, "do": "merge", "into": "m0404"},
                                  {"n": 4, "do": "drop"}), *(candidate(n) for n in range(1, 5)))

    assert lib.cards == {} and out.dropped == 4


def test_links_between_candidates_of_one_batch_become_card_links(home):
    _, lib = ruled(home, judged(add(1, links=[{"rel": "because", "to": "#2"}, {"rel": "likes", "to": "#2"}, {"rel": "because", "to": "#1"}]),
                                add(2, title="Second")), candidate(1), candidate(2))

    assert lib.cards["m0001"].links == [("because", "m0002")]
    assert "- because [[m0002]] Second" in lib.cards["m0001"].path.read_text()


def test_a_crowded_section_is_named_and_its_cards_move_into_subsections(home):
    for n in range(1, judge.CROWDED + 2):
        stored(home, "m%04d" % n, links=[("related", "m0001")] if n == 2 else [])
    lib = library(home)
    assert "ПЕРЕПОЛНЕННЫЙ РАЗДЕЛ infra, карточек прямо в нём 16" in judge._prompt([candidate()], [], lib)

    _, lib = ruled(home, judged(placed=[{"id": "m0001", "section": "infra/sqlite"}, {"id": "m0002", "section": "../x"}]), candidate())

    assert lib.cards["m0001"].section == "infra/sqlite" and lib.cards["m0002"].section == "infra"
    assert lib.cards["m0001"].path.is_file() and len(lib.cards) == 16 and lib.cards["m0002"].links == [("related", "m0001")]


def test_a_candidate_the_judge_passed_over_is_asked_about_once_more(home):
    llm = Llm([extracted(proposal())], [judged(), judged()])

    report = run.keep(home, Service(session()), llm)

    assert [t for t, _ in llm.prompts].count(judge.TASK) == 2 and report.waiting == 0


# --- failures -----------------------------------------------------------------------------------------

def test_a_failing_judge_keeps_the_candidates_and_the_next_pass_goes_on(home):
    service = Service(session())

    report = run.keep(home, service, Llm([extracted(proposal())], [RuntimeError("limit reached")]))
    assert report.waiting == 1 and "limit reached" in run.digest(report) and not library(home).cards

    report = run.keep(home, service, Llm([extracted()], [judged(add())]))
    assert report.waiting == 0 and len(library(home).active()) == 1


def test_another_model_than_the_judge_is_not_obeyed(home):
    report = run.keep(home, Service(session()), Llm([extracted(proposal())], [judged(add())]), model="gpt-7-judge")

    assert report.waiting == 1 and not library(home).cards and "WrongModel" in report.problems[0]


def test_a_stopped_service_is_reported(home):
    class Down:
        def changes(self, *_a):
            raise Unavailable("connection refused")

    assert "connection refused" in run.digest(run.keep(home, Down(), Llm()))


def test_a_model_failing_on_the_second_chat_keeps_what_the_first_gave(home):
    llm = Llm([extracted(proposal()), RuntimeError("429")], [judged(add())])

    run.keep(home, Service(session("s1"), session("s2")), llm)

    assert set(run.State(home).marks) == {"s1"} and len(library(home).active()) == 1


def test_unreadable_session_list_deletes_no_description(home):
    service = Service(session())
    run.keep(home, service, Llm([extracted()]))
    service.changes = lambda *_a: {"sources": [], "more": False, "sessions": None}

    run.keep(home, service, Llm())

    assert distill.description_path(home, "s1").exists()


# --- files a person edits ------------------------------------------------------------------------------

def test_a_card_survives_a_round_trip_and_a_hand_edit(home):
    stored(home, "m0001", text="# not a heading\nline two", why="a reason", links=[("because", "m0002")], before=["2026: older"])
    path = library(home).cards["m0001"].path
    path.write_text(path.read_text().replace("line two", "my own words"))

    card = library(home).cards["m0001"]

    assert card.text == "# not a heading\nmy own words" and card.why == "a reason"
    assert card.links == [("because", "m0002")] and card.before == ["2026: older"]


def test_a_file_that_is_no_card_is_left_alone(home):
    base = cards.root(home, None)
    cards.write(base / "infra" / "my-notes.md", "# Mine\n")

    ruled(home, judged(add(section="infra")), candidate())

    assert (base / "infra" / "my-notes.md").read_text() == "# Mine\n"


def test_descriptions_of_deleted_chats_go_and_a_continued_chat_adds_topics(home):
    service = Service(session("s1"), session("s2"))
    run.keep(home, service, Llm([extracted()]))
    service.sources = [session("s1", mark="2")]

    run.keep(home, service, Llm([{**extracted(), "topics": [{"title": "Later", "summary": "New turn."}]}]))

    text = distill.description_path(home, "s1").read_text()
    assert text.count("## Locks") == 1 and "## Later" in text and text.count("describes: ") == 1
    assert not distill.description_path(home, "s2").exists()


def test_remember_refuses_when_the_project_is_unknown(home):
    from recall.plugin.scope import Unreadable

    def unreadable(strict=False):
        if strict:
            raise Unreadable("projects.db is locked")
        return {"kind": "general"}

    made = CardTool(home, unreadable, str)

    assert "locked" in json.loads(made.handle({"action": "remember", "title": "T", "text": "x"}))["error"]
    assert not library(home).cards
    assert "saved" in json.loads(made.handle({"action": "remember", "title": "T", "text": "x", "everywhere": True}))


# --- memory_card ----------------------------------------------------------------------------------------

@pytest.fixture
def tool(home):
    ctx = FakeCtx("http://127.0.0.1:1", home)
    made = CardTool(home, lambda **_kw: {"kind": "general"}, lambda text: ctx.redact_text(text, force=True))
    return lambda **args: json.loads(made.handle(args))


def test_remember_saves_at_once_and_the_next_pass_only_files_it(home, tool):
    saved = tool(action="remember", type="preference", title="Plain words", text="Write plainly. %s" % SECRET)["saved"]
    card = library(home).cards[saved]
    assert card.pinned and card.section == cards.INBOX and SECRET not in card.path.read_text()

    llm = Llm(judge=[judged(placed=[{"id": saved, "section": "user", "type": "preference", "text": "changed"}])])
    report = run.keep(home, Service(), llm)

    card = library(home).cards[saved]
    assert card.section == "user" and card.text == "Write plainly. [REDACTED]" and report.outcomes[0][1].placed
    assert not list((cards.root(home, None) / cards.INBOX).glob("m*.md"))


def test_fix_pins_the_users_wording_and_keeps_the_old_one(home, tool):
    stored(home, "m0001")

    assert tool(action="fix", id="M0001", text="the right text")["fixed"] == "m0001"

    card = library(home).cards["m0001"]
    assert card.text == "the right text" and card.pinned and card.before == ["2026-10-01: old text about sqlite writer"]


def test_forget_removes_the_content_and_tells_the_judge_not_to_relearn_it(home, tool):
    stored(home, "m0001", sources=["2026-10-01 `s0`: «private words»"])
    stored(home, "m0002", links=[("because", "m0001")])

    assert tool(action="forget", id="m0001")["forgotten"] == "m0001"

    lib = library(home)
    text = lib.cards["m0001"].path.read_text()
    assert "private words" not in text and "old text" not in text and "recall: off" in text
    assert lib.cards["m0002"].links == []
    assert "Old m0001" in judge._prompt([candidate()], [], lib).split("ВЕЛЕЛ ЗАБЫТЬ")[1]


def test_browse_walks_the_tree_and_errors_are_answers(home, tool):
    run.keep(home, Service(session()), Llm([extracted(proposal())], [judged(add())]))

    (top,) = tool(action="browse")["memory"]
    (inner,) = tool(action="browse", section="infra/sqlite")["memory"]

    assert [(s["section"], s["cards"]) for s in top["sections"]] == [("infra", 1)]
    assert inner["about"] == "How the databases are used." and inner["cards"][0]["id"] == "m0001"
    assert "One writer process" in tool(action="show", id="m0001")["card"]
    assert "error" in tool(action="show", id="../../x") and "error" in tool(action="browse", section="nope")
    assert "error" in tool(action="fix", id="m0001") and "error" in tool(action="remember", title="x")


def test_the_tool_is_registered_and_remembers_into_the_current_project(tmp_path, monkeypatch):
    from recall.plugin import register

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    work = tmp_path / "shop"
    work.mkdir()
    make_projects_db(tmp_path, "shop", work)
    ctx = FakeCtx("http://127.0.0.1:1", work)
    register(ctx)

    out = json.loads(ctx.tools["memory_card"].handler({"action": "remember", "title": "T", "text": "words"}))

    assert out["project"] == "shop" and "memory-cards" in ctx.sections
