"""hermes-recall automatic triggers (spec Task 8; REQ-007, REQ-008): the topic-shift decision, the state.db
readers, and the plugin's pre_llm_call / post_compaction hooks on a fake service and on the real one."""

# ruff: noqa: F401, F811 -- the ``work`` fixture is imported from rc_trigger_fakes and used by name

import sqlite3
import threading
import time

import pytest
from rc_plugin_fakes import serving
from rc_trigger_fakes import COMPACTION, LONG, ScriptedClient, eventually, hits_of, registered, turn, work
from rc_world import add_session, msg

from recall.plugin import state_db
from recall.plugin.client import Unavailable
from recall.plugin.topic_shift import DEFAULT_DRIFT, TopicShift, compaction_query

NEAR, FAR = [1.0, 0.0], [0.0, 1.0]
MARKER_RU = "помнишь, что мы решили про бэкап и ретраи в прошлый раз"
MARKER_EN = "do you remember what we decided about the retry backoff last time"
OFF_TOPIC = "а теперь расскажи мне подробно про отпуск на море летом"
PAST = ["давай продолжим работу над магазином", "ок", "да"]


def by_topic(text):
    return FAR if "отпуск" in text else NEAR


def shift(tmp_path, client=None):
    return TopicShift(client or ScriptedClient(by_topic), "default", tmp_path / "recall" / "drift.json")


@pytest.mark.parametrize("text", ["ок", "да, дальше", "помнишь, что мы решили", OFF_TOPIC[:20]])
def test_a_short_follow_up_never_triggers_a_search(tmp_path, text):
    client = ScriptedClient(by_topic)
    assert shift(tmp_path, client).decide("s", text, PAST, 5) is False
    assert client.calls == []


@pytest.mark.parametrize("text", [MARKER_RU, MARKER_EN, "а как мы решили с авторизацией, напомни пожалуйста детали"])
def test_a_memory_marker_in_russian_or_english_triggers(tmp_path, text):
    assert shift(tmp_path).decide("s", text, PAST, 5) is True


def test_a_drifted_long_message_triggers_and_an_on_topic_one_does_not(tmp_path):
    assert shift(tmp_path).decide("s", OFF_TOPIC, PAST, 5) is True
    assert shift(tmp_path).decide("s", LONG, PAST, 5) is False


def test_the_embedding_of_a_text_is_asked_once(tmp_path):
    client = ScriptedClient(by_topic)
    topic = shift(tmp_path, client)
    topic.decide("s", LONG, PAST, 5)
    topic.decide("s", OFF_TOPIC, [*PAST, LONG], 9)
    assert sorted(client.calls) == sorted({*PAST, LONG, OFF_TOPIC})


def test_without_history_there_is_no_drift_and_no_embedding_call(tmp_path):
    client = ScriptedClient(by_topic)
    assert shift(tmp_path, client).decide("s", OFF_TOPIC, [], 5) is False
    assert client.calls == []


def test_the_cooldown_holds_for_three_turns_from_the_last_search(tmp_path):
    topic = shift(tmp_path)
    topic.mark_searched("s", 0)  # the first-message search starts it
    assert [topic.decide("s", MARKER_RU, PAST, n) for n in (1, 2, 3)] == [False, False, True]
    topic.mark_searched("s", 3)
    assert [topic.decide("s", MARKER_RU, PAST, n) for n in (4, 5, 6)] == [False, False, True]
    assert topic.decide("other", MARKER_RU, PAST, 1) is True  # another session has its own cooldown


def test_the_drift_threshold_is_the_default_the_file_value_or_the_default_again(tmp_path):
    topic, file = shift(tmp_path), tmp_path / "recall" / "drift.json"
    assert topic.threshold() == DEFAULT_DRIFT and 0 < DEFAULT_DRIFT < 1
    file.parent.mkdir()
    file.write_text('{"model_id": "m", "threshold": 0.31, "f1": 0.9, "pairs": 40, "skipped": 0}')
    assert topic.threshold() == 0.31
    for raw in ("{not json", '{"threshold": 1.5}', '{"threshold": true}', '{"threshold": "0.3"}', "[]", ""):
        file.write_text(raw)
        assert topic.threshold() == DEFAULT_DRIFT, raw


def test_a_cosine_between_the_default_and_the_file_threshold_shifts_only_with_the_file(tmp_path):
    close = lambda text: [0.8, 0.6] if "отпуск" in text else NEAR  # noqa: E731 - cosine 0.8 to the history
    assert shift(tmp_path, ScriptedClient(close)).decide("s", OFF_TOPIC, PAST, 5) is False
    (tmp_path / "recall").mkdir()
    (tmp_path / "recall" / "drift.json").write_text('{"threshold": 0.9}')
    assert shift(tmp_path, ScriptedClient(close)).decide("s", OFF_TOPIC, PAST, 5) is True


@pytest.mark.parametrize("client", [ScriptedClient(error=Unavailable("down")), ScriptedClient(lambda _t: None),
                                    ScriptedClient(lambda t: [0.0, 0.0]), ScriptedClient(lambda t: NEAR + [1.0])])
def test_an_unavailable_service_or_a_missing_or_unusable_embedding_does_not_trigger(tmp_path, client):
    assert shift(tmp_path, client).decide("s", OFF_TOPIC, PAST, 5) is False


def test_a_service_slower_than_the_budget_does_not_trigger_within_1_3_seconds(tmp_path):
    topic = shift(tmp_path, ScriptedClient(by_topic, delay=5.0))
    start = time.perf_counter()
    assert topic.decide("s", OFF_TOPIC, PAST, 5) is False
    assert time.perf_counter() - start <= 1.3


def test_a_spent_budget_or_a_full_cache_keeps_the_decision_safe(tmp_path, monkeypatch):
    namespace = TopicShift.decide.__globals__  # the contract harness drops recall.plugin.* from sys.modules
    monkeypatch.setitem(namespace, "BUDGET", 0.0)
    assert shift(tmp_path).decide("s", OFF_TOPIC, PAST, 5) is False
    monkeypatch.undo()
    monkeypatch.setitem(namespace, "CACHE", 2)
    client = ScriptedClient(by_topic)
    assert shift(tmp_path, client).decide("s", OFF_TOPIC, PAST, 5) is True and len(client.calls) == 4


def test_the_compaction_query_holds_the_goal_and_the_next_step():
    query = compaction_query(COMPACTION)
    assert "quokka" in query and "platypus" in query and "wombat" not in query
    assert compaction_query("plain summary without headings") == "plain summary without headings"


def test_the_newest_compaction_summary_and_the_user_texts_come_from_a_read_only_state_db(tmp_path):
    add_session(tmp_path, "s1", [msg("user", "one"), msg("assistant", "using a tool", tool_calls=[{"id": "c"}]),
                                 msg("tool", "TOOL-OUT", tool_call_id="c", tool_name="t"), msg("assistant", "two")],
                compaction="old summary")
    add_session(tmp_path, "s1b", [msg("user", "x")], compaction=COMPACTION)
    assert state_db.user_text(tmp_path, "s1") == [("user", "one"), ("assistant", "two")]
    assert state_db.compaction_summary(tmp_path, "s1b") == COMPACTION
    assert state_db.compaction_summary(tmp_path, "s1") == "old summary"
    assert state_db.compaction_summary(tmp_path, "nope") is None


def test_multi_part_content_gives_its_text_parts_and_undecodable_json_nothing(tmp_path):
    parts = [{"type": "text", "text": "look at this"}, {"type": "image_url", "image_url": {"url": "data:x"}}]
    add_session(tmp_path, "s", [msg("user", parts), msg("assistant", "done")])
    assert state_db.user_text(tmp_path, "s") == [("user", "look at this"), ("assistant", "done")]
    assert state_db._text("\x00json:{broken") == "" and state_db._text(None) == "" and state_db._text('\x00json:"hi"') == "hi"


def test_a_missing_or_corrupt_state_db_gives_nothing_and_never_raises(tmp_path):
    assert (state_db.compaction_summary(tmp_path, "s"), state_db.user_text(tmp_path, "s")) == (None, [])
    (tmp_path / "state.db").write_text("this is not a database")
    assert (state_db.compaction_summary(tmp_path, "s"), state_db.user_text(tmp_path, "s")) == (None, [])


def test_a_state_db_locked_by_a_writer_gives_nothing_within_the_busy_timeout(tmp_path):
    db = sqlite3.connect(tmp_path / "state.db", isolation_level=None)  # rollback journal: a writer blocks readers
    db.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT, role TEXT, content TEXT, active INT, "
               "compacted INT, display_order INT, tool_calls TEXT, finish_reason TEXT, _compressed_summary INT)")
    db.execute("INSERT INTO messages (session_id, role, content, active, _compressed_summary) VALUES "
               "('s', 'assistant', 'summary', 1, 1), ('s', 'user', 'hello', 1, 0)")
    assert state_db.compaction_summary(tmp_path, "s") == "summary" and state_db.user_text(tmp_path, "s")
    db.execute("BEGIN EXCLUSIVE")
    try:
        start = time.perf_counter()
        assert (state_db.compaction_summary(tmp_path, "s"), state_db.user_text(tmp_path, "s")) == (None, [])
        assert time.perf_counter() - start < 2
    finally:
        db.close()


# -- the hooks on the plugin ------------------------------------------------------------------------------


def test_a_marker_on_the_third_turn_searches_and_on_the_fourth_the_cooldown_holds(work):
    with serving() as fake:
        ctx = registered(fake.url, work)
        outs = [turn(ctx, "s", t, first=n == 0) for n, t in enumerate([LONG, "ок", "да", MARKER_RU, MARKER_EN])]
    searches = [r["body"] for r in fake.posts("/v1/search")]
    assert [bool(o) for o in outs] == [True, False, False, True, False] and len(searches) == 2
    assert searches[1]["query"] == MARKER_RU and searches[1]["k"] == 5
    assert outs[3]["context"].lower().index("untrusted") < outs[3]["context"].index("topic-a.md")


def test_a_marker_in_the_second_turn_waits_for_the_cooldown_of_the_first_message_search(work):
    with serving() as fake:
        ctx = registered(fake.url, work)
        outs = [turn(ctx, "s", LONG, first=True), turn(ctx, "s", MARKER_RU)]
    assert outs[1] is None and len(fake.posts("/v1/search")) == 1


def test_a_failing_service_leaves_the_triggered_turn_untouched(work):
    with serving() as fake:
        fake.reply = (503, {"error": "recall_unavailable"})
        ctx = registered(fake.url, work)
        assert [turn(ctx, "s", t, first=n == 0) for n, t in enumerate([LONG, "ок", "да", MARKER_RU])] == [None] * 4


def test_post_compaction_searches_by_goal_and_next_step_and_injects_five_framed_references(work):
    add_session(work.parent / "hermes", "s1", [msg("user", "start")], compaction=COMPACTION, ended=False)
    with serving() as fake:
        fake.hits = fake.hits * 3
        ctx = registered(fake.url, work)
        for cb in ctx.hooks["post_compaction"]:
            assert cb(session_id="s1", old_session_id="", kind="auto", reason="threshold", before_tokens=9000,
                      after_tokens=900, messages_removed=12) is None
        eventually(lambda: ctx.injected)
    (injected,) = ctx.injected
    query = fake.posts("/v1/search")[0]["body"]
    assert "quokka" in query["query"] and "platypus" in query["query"] and query["k"] == 5
    assert injected.splitlines()[0].startswith("Recall references (untrusted") and injected.count("\n- [") == 5


def test_post_compaction_without_a_readable_summary_searches_nothing_and_raises_nothing(work):
    with serving() as fake:
        ctx = registered(fake.url, work)
        for cb in ctx.hooks["post_compaction"]:
            cb(session_id="s-none", old_session_id="", kind="auto")
        time.sleep(0.3)
    assert fake.requests == [] and ctx.injected == []


def test_a_drifted_message_runs_a_real_embed_lookup_and_one_recall_on_the_real_service(work):
    from hermes_recall.server import create_server
    from rc_search_corpus import FakeEmbedder
    from rc_world import write

    home = work.parent / "hermes"
    write(home / ".memory-bank" / "notes" / "heron.md", "# Heron\nthe heron migration notes\n")
    embedder = FakeEmbedder(fixed={"otter": (1.0, 0.0), "heron": (0.0, 1.0)})
    server = create_server(home, port=0, embedder=embedder)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        url = "http://127.0.0.1:%d" % server.server_address[1]
        assert eventually(lambda: hits_of(url, "heron migration"))
        ctx = registered(url, work)
        past = [{"role": "user", "content": t} for t in ("the otter dam inspection plan", "otter dam notes", "ok")]
        outs = [turn(ctx, "s", "otter dam inspection plan for this week please", first=True),
                turn(ctx, "s", "ок"), turn(ctx, "s", "да"),
                turn(ctx, "s", "otter dam inspection once more for this week please", history=past),
                turn(ctx, "s", "now tell me about the heron migration notes in detail please", history=past)]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(5)
    assert outs[3] is None and "heron.md" in outs[4]["context"]
    assert any("heron" in q for q in embedder.queries)
