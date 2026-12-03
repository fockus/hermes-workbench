"""Coordination delivery stage 1: mid-turn inbox delivery with accumulated spans, and the urgent flag.

* ``MidTurnTest`` — D1: ``pre_llm_call`` stages a turn's first chunk; the core's per-model-call
  ``llm_request`` middleware (``agent/turn_api_request.py``) delivers later arrivals as one extra
  user turn in that request, injecting only bytes the turn has not staged yet. When
  ``pre_llm_call`` found nothing, the middleware stages the turn's first chunk itself, so a message
  arriving before the first provider request does not wait a whole turn. The staged span
  accumulates and commits once at ``post_llm_call``; a crash before that point redelivers everything
  (at-least-once); a withheld/blocked turn commits nothing; the no-new-bytes path stays a stat +
  offset read (no scan).
* ``CarrierDialectTest`` — D1b: the block only enters a request whose dialect can carry it — typed
  ``input_text`` on the Codex Responses wire, a ``{"text": ...}`` block merged into the user tail for
  Bedrock Converse (None on an assistant tail), a plain user message otherwise, and None without
  consuming the span for an unknown shape.
* ``UrgentTest`` — D2: ``agents_msg {urgent: true}`` still writes the inbox, renders ``[urgent]``
  in the injected line and sends one owner copy through the notify seam on its own 20/h bucket;
  notify off is an honest ``urgent_skipped: notify_disabled``; quiet hours do not apply; the
  notification text is scrubbed.
* ``MbInboxUrgentTest`` — D3: ``mb-inbox.sh send ... --urgent`` passes the flag to
  ``inbox.main``, hits the seam once, and a plain send never touches it.
"""

import contextlib
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime
from pathlib import Path
from unittest import mock

try:  # package import under ``unittest discover`` from the plugin root
    from . import support
except ImportError:  # top-level import under ``discover -s tests``
    import support

plugin = support.load()
registry = plugin.registry
inbox_mod = plugin.inbox
notify = plugin.notify

TOKEN = "867530912:AAFakeUrgentTokenValueThatMustNeverLeak0123456789"
SECRET = "AAFakeUrgentTokenValueThatMustNeverLeak0123456789"
CHAT_ID = 424242
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mb-inbox.sh"
WITHHELD = "[Message withheld: a pre_llm_call policy hook blocked it.]"


class MidTurnTest(unittest.TestCase):
    """D1: pre_llm_call stages a turn's first chunk; the core's llm_request delivers extensions."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)
        self.inbox = self.hooks.inbox

    def append(self, text):
        self.inbox.append("sess-b", "sess-a", text)

    def pre(self, turn="t1"):
        out = self.hooks.pre_llm_call(session_id="sess-b", user_message="hi", turn_id=turn)
        return out["context"] if out else None

    def midturn(self, turn="t1", request=None, key="messages"):
        """Call the real llm_request handler on a provider request shaped like the core's."""
        request = request if request is not None else {key: [{"role": "user", "content": "hi"}]}
        return self.hooks.llm_request(request=request, session_id="sess-b", turn_id=turn)

    @staticmethod
    def carried(result):
        """The block the middleware appended to the effective provider request."""
        payload = result["request"]
        key = "messages" if isinstance(payload.get("messages"), list) else "input"
        return payload[key][-1]["content"]

    def receipt(self, turn, block, request):
        """The provider request carried ``block`` and the provider answered it."""
        self.hooks.pre_api_request(turn_id=turn, api_request_id=request,
                                   request_messages=[{"role": "user", "content": block}])
        self.hooks.post_api_request(turn_id=turn, api_request_id=request)

    def receipt_result(self, turn, result, request):
        """The core's pre_api_request sees the post-middleware request; the provider answers it."""
        payload = result["request"]
        messages = payload.get("messages") if isinstance(payload.get("messages"), list) else payload.get("input")
        self.hooks.pre_api_request(turn_id=turn, api_request_id=request, request_messages=messages)
        self.hooks.post_api_request(turn_id=turn, api_request_id=request)

    def test_a_message_arriving_after_the_first_injection_is_delivered_on_the_next_model_call(self):
        self.append("one")
        first = self.pre()
        self.assertIn('"one"', first)
        self.receipt("t1", first, "api-1")
        # The first request was answered, but the turn is not over: nothing may be committed yet.
        self.assertTrue(self.inbox.has_new("sess-b"))
        self.append("two")
        result = self.midturn()  # the next provider request of the SAME turn
        self.assertIsNotNone(result, "a message that arrived mid-turn was not delivered")
        block = self.carried(result)
        self.assertIn('"two"', block)
        self.assertNotIn('"one"', block)
        self.assertEqual(result["request"]["messages"][-1], {"role": "user", "content": block})
        self.assertEqual((result.get("source"), result.get("reason")),
                         ("agents-board", "mid-turn inbox delivery"))
        self.receipt_result("t1", result, "api-2")
        self.hooks.post_llm_call(turn_id="t1")
        self.assertFalse(self.inbox.has_new("sess-b"))
        self.assertIsNone(self.pre(turn="t2"))

    def test_an_empty_staging_turn_delivers_its_first_chunk_at_llm_request(self):
        # Core order is pre_llm_call -> llm_request, so an empty staging at llm_request means the
        # turn's first call already ran and found nothing; a message arriving since would otherwise
        # wait a whole turn. The chunk comes from .pos through the same stage() path.
        self.assertIsNone(self.pre(turn="fresh"))
        self.append("late")
        result = self.midturn(turn="fresh")
        self.assertIsNotNone(result, "a message arriving after an empty pre_llm_call waited a turn")
        block = self.carried(result)
        self.assertIn('"late"', block)
        self.assertEqual(result["request"]["messages"][-1], {"role": "user", "content": block})
        # Delivered once: the same turn's next request with no new bytes is a no-op.
        self.assertIsNone(self.midturn(turn="fresh"))
        self.receipt_result("fresh", result, "api-1")
        self.hooks.post_llm_call(turn_id="fresh")
        self.assertFalse(self.inbox.has_new("sess-b"))
        self.assertIsNone(self.pre(turn="next"))

    def test_a_turn_already_staged_at_pre_llm_call_only_extends(self):
        self.append("one")
        first = self.pre()
        before = self.hooks._delivery.snapshot("t1", "sess-b")
        self.append("two")
        result = self.midturn()
        after = self.hooks._delivery.snapshot("t1", "sess-b")
        # No second stage: the extension accumulates on the SAME span start.
        self.assertEqual(after.start, before.start)
        self.assertGreater(after.end, before.end)
        self.assertIn('"two"', self.carried(result))
        self.assertNotIn('"one"', self.carried(result))
        self.receipt("t1", first, "api-1")
        self.receipt_result("t1", result, "api-2")
        self.hooks.post_llm_call(turn_id="t1")
        self.assertFalse(self.inbox.has_new("sess-b"))

    def test_already_injected_bytes_are_never_reinjected_within_the_turn(self):
        self.append("m0")
        self.append("m1")
        first = self.pre()
        self.assertEqual(first.count('from "sess-a"'), 2)
        # No new bytes: a repeated model call is a no-op, not a duplicate block.
        self.assertIsNone(self.midturn())
        for i in range(7):
            self.append("x%d" % i)
        block = self.carried(self.midturn())
        self.assertEqual(block.count('from "sess-a"'), 5)  # the per-injection cap holds
        for text in ("m0", "m1"):
            self.assertNotIn('"%s"' % text, block)
        for text in ("x0", "x4"):
            self.assertIn('"%s"' % text, block)
        self.assertIn("2 more pending", block)

    def test_a_crash_before_turn_end_redelivers_every_uncommitted_message_once(self):
        self.append("one")
        first = self.pre()
        self.receipt("t1", first, "api-1")  # delivered to the provider, but the turn never finalized
        self.append("two")
        restarted = plugin.Hooks(support.FakeCtx(), registry.Board(self.board.root))
        block = restarted.pre_llm_call(session_id="sess-b", user_message="hi", turn_id="t2")["context"]
        self.assertEqual(block.count('"one"'), 1)
        self.assertEqual(block.count('"two"'), 1)
        support.provider_receipt(restarted, "t2", block)
        self.assertFalse(restarted.inbox.has_new("sess-b"))

    def test_a_withheld_turn_never_commits_and_redelivers(self):
        self.append("one")
        self.pre()
        # The veto replaces the user message with the withheld marker; no request carries the block.
        self.hooks.pre_api_request(turn_id="t1", api_request_id="blocked",
                                   request_messages=[{"role": "user", "content": WITHHELD}])
        self.hooks.post_api_request(turn_id="t1", api_request_id="blocked")
        self.hooks.post_llm_call(turn_id="t1")
        self.assertFalse(self.inbox.pos_path("sess-b").exists())
        self.assertIn('"one"', self.pre(turn="t2"))

    def test_a_turn_with_an_unconfirmed_later_injection_commits_nothing(self):
        self.append("one")
        first = self.pre()
        self.receipt("t1", first, "api-1")
        self.append("two")
        self.assertIn('"two"', self.carried(self.midturn()))
        # The second injection never reaches a provider request (withheld, or a local finalization).
        self.hooks.pre_api_request(turn_id="t1", api_request_id="api-2",
                                   request_messages=[{"role": "user", "content": WITHHELD}])
        self.hooks.post_api_request(turn_id="t1", api_request_id="api-2")
        self.hooks.post_llm_call(turn_id="t1")
        self.assertFalse(self.inbox.pos_path("sess-b").exists())
        restarted = plugin.Hooks(support.FakeCtx(), registry.Board(self.board.root))
        block = restarted.pre_llm_call(session_id="sess-b", user_message="hi", turn_id="t2")["context"]
        self.assertEqual(block.count('"one"'), 1)
        self.assertEqual(block.count('"two"'), 1)

    def test_the_no_new_bytes_path_never_scans_the_inbox(self):
        self.append("one")
        self.pre()
        called = []
        original = inbox_mod.Inbox.scan_extension

        def tripwire(self, *args, **kwargs):
            called.append(1)
            return original(self, *args, **kwargs)

        with mock.patch.object(inbox_mod.Inbox, "scan_extension", tripwire):
            self.assertIsNone(self.midturn())
            self.assertIsNone(self.pre())
        self.assertEqual(called, [])

    def test_a_torn_only_extension_cannot_block_the_confirmed_span(self):
        # A rejected tail scanned mid-turn must never move .qpos past the turn's delivered but
        # still-uncommitted prefix: that would make the next turn skip those messages.
        self.append("one")
        first = self.pre()
        self.receipt("t1", first, "api-1")
        with open(self.inbox.path("sess-b"), "ab") as stream:
            stream.write(b"\n2026-12-02T10:00:01+00:00 sess-a -")  # a torn, unterminated fragment
        self.assertIsNone(self.midturn())  # nothing deliverable past the staged span
        self.hooks.post_llm_call(turn_id="t1")
        self.assertFalse(self.inbox.read("sess-b", consume=False)[0])
        self.assertIsNone(self.pre(turn="t2"))  # the delivered message was committed, not lost

    def test_a_request_without_messages_never_stages_an_undeliverable_extension(self):
        self.append("one")
        self.pre()
        self.append("two")
        self.assertIsNone(self.midturn(request={"model": "only-a-model"}))
        # The extension was not consumed: the next request that can carry it still gets it.
        self.assertIn('"two"', self.carried(self.midturn()))

    def test_codex_responses_input_carries_the_block_and_confirms(self):
        self.append("one")
        self.receipt("t1", self.pre(), "api-1")
        self.append("two")
        result = self.midturn(request={"input": [{"role": "user", "content": "hi"}]})
        self.assertIsNotNone(result)
        self.assertEqual(result["request"]["input"][-1]["role"], "user")
        self.assertIn('"two"', result["request"]["input"][-1]["content"])
        self.receipt_result("t1", result, "api-2")
        self.hooks.post_llm_call(turn_id="t1")
        self.assertFalse(self.inbox.has_new("sess-b"))

    def test_a_side_question_turn_never_touches_the_parent_staging(self):
        self.append("one")
        self.pre()
        self.append("two")
        # agent/side_question_request.py:139 passes "<parent turn>:side_question".
        self.assertIsNone(self.midturn(turn="t1:side_question"))
        self.assertIn('"two"', self.carried(self.midturn()))


class CarrierDialectTest(unittest.TestCase):
    """D1b: the framed block enters only a request whose dialect can carry it.

    The middleware sees outgoing provider kwargs and their shape depends on the route: chat
    completions / Anthropic ``messages`` (role messages, string content), the Responses ``input``
    item list (typed on the ChatGPT Codex backend), and Bedrock Converse (block-list ``messages``
    with strict user/assistant alternation). A request that cannot carry the block must leave the
    staged span untouched: the chunk then rides the next turn that can, at-least-once.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.hooks = plugin.Hooks(support.FakeCtx(), self.board)
        self.inbox = self.hooks.inbox

    def pre(self, turn="t1"):
        out = self.hooks.pre_llm_call(session_id="sess-b", user_message="hi", turn_id=turn)
        return out["context"] if out else None

    def midturn(self, request, turn="t1"):
        return self.hooks.llm_request(request=request, session_id="sess-b", turn_id=turn)

    def staged_turn(self):
        """One confirmed chunk delivered at pre_llm_call, then ``two`` arrives mid-turn."""
        self.inbox.append("sess-b", "sess-a", "one")
        first = self.pre()
        self.hooks.pre_api_request(turn_id="t1", api_request_id="api-1",
                                   request_messages=[{"role": "user", "content": first}])
        self.hooks.post_api_request(turn_id="t1", api_request_id="api-1")
        self.inbox.append("sess-b", "sess-a", "two")

    def carried(self, result, key="messages"):
        return result["request"][key][-1]["content"]

    def test_a_typed_codex_input_gets_the_core_s_own_typed_user_item(self):
        # The ChatGPT Codex backend rejects string content with 400 (#51512); every role item there
        # carries typed parts (codex_responses_adapter.py:712-716,959-989), so the appended item must
        # be the same shape the core emits for a user text: message + input_text part.
        self.staged_turn()
        typed = {"type": "message", "role": "user",
                 "content": [{"type": "input_text", "text": "hi"}]}
        result = self.midturn({"model": "gpt-5.2-codex", "input": [typed]})
        self.assertIsNotNone(result)
        item = result["request"]["input"][-1]
        self.assertEqual(item["type"], "message")
        self.assertEqual(item["role"], "user")
        self.assertIsInstance(item["content"], list)
        self.assertEqual([part["type"] for part in item["content"]], ["input_text"])
        self.assertIn('"two"', item["content"][0]["text"])
        self.assertNotIn('"one"', item["content"][0]["text"])
        # The core's preflight sees the block and the provider answers it.
        self.hooks.pre_api_request(turn_id="t1", api_request_id="api-2",
                                   request_messages=result["request"]["input"])
        self.hooks.post_api_request(turn_id="t1", api_request_id="api-2")
        self.hooks.post_llm_call(turn_id="t1")
        self.assertFalse(self.inbox.has_new("sess-b"))

    def test_a_plain_codex_input_keeps_the_plain_user_item(self):
        self.staged_turn()
        result = self.midturn({"input": [{"role": "user", "content": "hi"}]})
        self.assertIsNotNone(result)
        item = result["request"]["input"][-1]
        self.assertEqual(set(item), {"role", "content"})
        self.assertEqual(item["role"], "user")
        self.assertIn('"two"', item["content"])

    def test_a_bedrock_user_tail_gets_the_block_merged_into_its_content(self):
        # Converse needs a user turn first and last (bedrock_adapter.py:1003-1040): a text block is
        # added to the existing user tail, never a new turn, and its shape is {"text": ...}.
        self.staged_turn()
        request = {"messages": [
            {"role": "user", "content": [{"text": "hi"}]},
            {"role": "assistant", "content": [{"text": "answer"}]},
            {"role": "user", "content": [{"text": "tool loop"}]},
        ]}
        result = self.midturn(request)
        self.assertIsNotNone(result)
        messages = result["request"]["messages"]
        self.assertEqual(len(messages), 3, "Converse alternation: the block must not add a turn")
        self.assertEqual(messages[-1]["role"], "user")
        self.assertEqual([set(block) for block in messages[-1]["content"]], [{"text"}, {"text"}])
        self.assertIn('"two"', messages[-1]["content"][-1]["text"])
        self.assertEqual(len(request["messages"][-1]["content"]), 1)  # the caller's request is untouched
        self.hooks.pre_api_request(turn_id="t1", api_request_id="api-2",
                                   request_messages=messages)
        self.hooks.post_api_request(turn_id="t1", api_request_id="api-2")
        self.hooks.post_llm_call(turn_id="t1")
        self.assertFalse(self.inbox.has_new("sess-b"))

    def test_a_bedrock_assistant_tail_is_not_extended_and_the_span_stays_unconsumed(self):
        self.staged_turn()
        request = {"messages": [
            {"role": "user", "content": [{"text": "hi"}]},
            {"role": "assistant", "content": [{"text": "answer"}]},
        ]}
        self.assertIsNone(self.midturn(request))
        # Still unread: the next request that can carry it gets the same chunk.
        self.assertIn('"two"', self.carried(self.midturn(
            {"messages": [{"role": "user", "content": "hi"}]})))

    def test_an_anthropic_messages_list_keeps_the_plain_append(self):
        # Anthropic text blocks carry ``type``; consecutive same-role turns are combined there, so
        # one plain user message is the right carrier and must stay exactly that.
        self.staged_turn()
        result = self.midturn({"messages": [
            {"role": "user", "content": [{"type": "text", "text": "hi"}]}]})
        self.assertIsNotNone(result)
        self.assertEqual(result["request"]["messages"][-1]["role"], "user")
        self.assertIsInstance(result["request"]["messages"][-1]["content"], str)

    def test_an_unknown_carrier_shape_consumes_nothing(self):
        self.staged_turn()
        for request in ({"input": "a prompt string"}, {"messages": "nope"},
                        {"input": [{"type": "function_call", "name": "f"}]},
                        {"messages": []}, {"input": []}, {"prompt": "gemini-ish"}, {}):
            with self.subTest(request=request):
                self.assertIsNone(self.midturn(request))
        self.assertIn('"two"', self.carried(self.midturn(
            {"messages": [{"role": "user", "content": "hi"}]})))


class UrgentCase(unittest.TestCase):
    """A board, a recording notify seam, and no sender thread left behind."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        self.board = registry.Board(self.home / ".memory-bank" / "agents")
        self.board.start_session(session_id="sess-sender", platform="cli")
        self.board.start_session(session_id="sess-recv", platform="cli")
        self.posts = []
        self.notifiers = []
        self._threads_before = {thread for thread in threading.enumerate()
                                if thread.name == notify.THREAD_NAME}
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ[notify.TOKEN_ENV] = TOKEN
        patcher = mock.patch.object(notify, "_post", self._record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        for notifier in self.notifiers:
            notifier.flush(10)
        for thread in threading.enumerate():
            if thread.name == notify.THREAD_NAME and thread not in self._threads_before:
                thread.join(10)

    def _record(self, url, data, timeout):
        self.posts.append(data)

    def notifier(self, mapping=None, local=None):
        config = notify.NotifyConfig.from_mapping(
            {"enabled": True, "chat_id": CHAT_ID, **(mapping or {})})
        instance = notify.Notifier(config, local_now=local or (lambda: datetime(2026, 12, 2, 12, 0)))
        self.notifiers.append(instance)
        return instance

    def hooks(self, notifier):
        return plugin.Hooks(support.FakeCtx(), self.board, notifier=notifier)

    def sent(self):
        return [urllib.parse.parse_qs(post.decode())["text"][0] for post in self.posts]

    def send(self, hooks, text="heads up", **extra):
        args = {"to": "sess-recv", "text": text, **extra}
        return json.loads(hooks.msg(args, session_id="sess-sender"))


class UrgentTest(UrgentCase):
    """D2: the inbox is the delivery of record; the owner copy is an at-most-once notification."""

    def test_urgent_writes_the_inbox_and_sends_one_owner_copy(self):
        hooks = self.hooks(self.notifier())
        out = self.send(hooks, "deploy is broken", urgent=True)
        self.assertTrue(out["ok"])
        records = hooks.inbox.read("sess-recv", consume=False)[0]
        self.assertEqual([(record["text"], record["urgent"]) for record in records],
                         [("deploy is broken", True)])
        self.assertIn(" !U -> deploy is broken", hooks.inbox.path("sess-recv").read_text("utf-8"))
        hooks.notifier.flush(5)
        self.assertEqual(self.sent(), ["🔔 urgent от sess-sender к sess-recv: deploy is broken"])

    def test_a_normal_message_never_touches_the_notifier(self):
        hooks = self.hooks(self.notifier())
        self.assertTrue(self.send(hooks, "normal note")["ok"])
        hooks.notifier.flush(1)
        self.assertEqual(self.posts, [])

    def test_notify_disabled_is_an_honest_skip_and_the_send_still_succeeds(self):
        hooks = self.hooks(self.notifier({"enabled": False}))
        out = self.send(hooks, "heads up", urgent=True)
        self.assertTrue(out["ok"])
        self.assertEqual(out["urgent_skipped"], "notify_disabled")
        hooks.notifier.flush(1)
        self.assertEqual(self.posts, [])
        self.assertEqual(hooks.inbox.read("sess-recv", consume=False)[0][0]["text"], "heads up")

    def test_urgent_has_its_own_rate_bucket(self):
        hooks = self.hooks(self.notifier({"max_per_hour": 1, "urgent_max_per_hour": 1}))
        first = self.send(hooks, "first", urgent=True)
        second = self.send(hooks, "second", urgent=True)
        self.assertTrue(first.get("urgent"))
        self.assertTrue(second.get("urgent_rate_limited"))
        self.assertEqual([record["text"] for record in hooks.inbox.read("sess-recv", consume=False)[0]],
                         ["first", "second"])  # the inbox write is the delivery of record
        # The failure bucket is separate: one failure notification still goes.
        self.assertTrue(hooks.notifier.event(status="failed", kind="subagent", agent_id="sub-1"))
        hooks.notifier.flush(5)
        self.assertEqual(len(self.posts), 2)

    def test_quiet_hours_do_not_apply_to_urgent(self):
        moment = datetime(2026, 12, 2, 12, 0)  # inside 11:00-13:00
        notifier = self.notifier({"quiet_hours": {"enabled": True, "start": "11:00", "end": "13:00"}},
                                 local=lambda: moment)
        self.assertFalse(notifier.event(status="failed", kind="subagent", agent_id="sub-1"))
        out = self.send(self.hooks(notifier), "live incident", urgent=True)
        self.assertTrue(out.get("urgent"))
        notifier.flush(5)
        self.assertEqual(self.sent(), ["🔔 urgent от sess-sender к sess-recv: live incident"])

    def test_the_owner_copy_is_scrubbed_one_line_and_never_leaks_the_token(self):
        hooks = self.hooks(self.notifier())
        text = "key %s and ghp_%s\nsecond line" % (TOKEN, "d" * 36)
        out = self.send(hooks, text, urgent=True)
        hooks.notifier.flush(5)
        sent = self.sent()[0]
        self.assertIn("[redacted]", sent)
        self.assertNotIn(SECRET, sent)
        self.assertNotIn("ghp_", sent)
        self.assertNotIn("\n", sent)
        self.assertLessEqual(len(sent), notify.MAX_TEXT)
        self.assertNotIn(SECRET, json.dumps(out))

    def test_old_and_new_records_parse_and_the_frame_marks_urgency(self):
        box = inbox_mod.Inbox(self.board.root)
        path = box.path("sess-b")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("2026-12-02T10:00:00+00:00 sess-a -> old format\n", "utf-8")
        box.append("sess-b", "sess-a", "flagged", urgent=True)
        box.append("sess-b", "sess-a", "plain")
        records = box.read("sess-b", consume=False)[0]
        self.assertEqual([(record["text"], record["urgent"]) for record in records],
                         [("old format", False), ("flagged", True), ("plain", False)])
        block = plugin.frame.messages(records)
        self.assertIn('from "sess-a" [urgent]: "flagged"', block)
        self.assertIn('from "sess-a": "old format"', block)
        self.assertNotIn('from "sess-a" [urgent]: "plain"', block)

    def test_the_urgent_bucket_defaults_to_twenty_per_hour_and_is_separate(self):
        self.assertEqual(notify.NotifyConfig().urgent_max_per_hour, 20)
        notifier = self.notifier()
        self.assertIsNot(notifier.bucket, notifier.urgent_bucket)
        self.assertEqual(notifier.urgent_bucket.per_hour, 20)

    def test_the_tool_schema_carries_an_optional_urgent_boolean(self):
        prop = plugin.MSG_SCHEMA["parameters"]["properties"]["urgent"]
        self.assertEqual(prop["type"], "boolean")
        self.assertNotIn("urgent", plugin.MSG_SCHEMA["parameters"].get("required", []))


class MbInboxUrgentTest(UrgentCase):
    """D3: the external shell client can send an urgent copy; a plain send stays silent."""

    def run_script(self, *args):
        env = {**os.environ, "HERMES_HOME": str(self.home)}
        env.pop(notify.TOKEN_ENV, None)  # no config means no network; never inherit the test token
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True,
                              env=env, timeout=30)

    def inbox_file(self, key="sess-b"):
        return self.home / ".memory-bank" / "agents" / "inbox" / (key + ".md")

    def test_the_script_send_urgent_round_trip_marks_the_record(self):
        sent = self.run_script("send", "sess-b", "urgent via shell", "--urgent")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertIn(" !U -> urgent via shell", self.inbox_file().read_text("utf-8"))
        read = self.run_script("read", "sess-b")
        self.assertEqual(read.returncode, 0, read.stderr)
        self.assertIn("[urgent]", read.stdout)

    def test_the_script_without_urgent_writes_no_flag(self):
        sent = self.run_script("send", "sess-b", "plain via shell")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertNotIn(" !U ", self.inbox_file().read_text("utf-8"))

    def test_the_cli_urgent_send_hits_the_notify_seam_once(self):
        notifier = self.notifier()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = inbox_mod.main(["send", "sess-b", "from the cli", "--urgent"],
                                  board=self.board, notifier=notifier)
        self.assertEqual(code, 0)
        notifier.flush(5)
        self.assertEqual(self.sent(), ["🔔 urgent от external к sess-b: from the cli"])

    def test_the_cli_without_urgent_makes_no_notify_call(self):
        notifier = self.notifier()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            code = inbox_mod.main(["send", "sess-b", "plain"], board=self.board, notifier=notifier)
        self.assertEqual(code, 0)
        notifier.flush(1)
        self.assertEqual(self.posts, [])

    def test_from_home_reads_settings_and_legacy_subtrees(self):
        import yaml
        for subtree in ("settings", "config"):
            with self.subTest(subtree=subtree):
                config = {"plugins": {"entries": {"agents-board": {
                    subtree: {"notify": {"enabled": True, "chat_id": CHAT_ID,
                                         "urgent_max_per_hour": 5}}}}}}
                (self.home / "config.yaml").write_text(yaml.safe_dump(config), "utf-8")
                loaded = notify.NotifyConfig.from_home(self.home)
                self.assertTrue(loaded.enabled)
                self.assertEqual(loaded.chat_id, str(CHAT_ID))
                self.assertEqual(loaded.urgent_max_per_hour, 5)

    def test_from_home_reports_a_malformed_file_without_echoing_it(self):
        (self.home / "config.yaml").write_text("plugins: '%s'\n" % TOKEN, "utf-8")
        config = notify.NotifyConfig.from_home(self.home)
        self.assertFalse(config.enabled)
        self.assertTrue(config.problems)
        self.assertNotIn(SECRET, " ".join(config.problems))


if __name__ == "__main__":
    unittest.main()
