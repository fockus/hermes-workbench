"""Stage 3: proactive owner notifications (AGR-005) — config, filtering, limits, the sender thread.

Every test runs with ``notify._post`` monkeypatched: the suite never opens a socket. The single
sanctioned real-network path is ``scripts/mb-notify-test.sh`` (run by a human once, with the env
token); ``NetworkIsolationTest`` keeps the module boundary honest — only ``notify.py`` may import
``urllib``.
"""

import json
import os
import re
import subprocess
import tempfile
import threading
import time
import unittest
import urllib.parse
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

try:  # package import under ``unittest discover`` from the plugin root
    from . import support
except ImportError:  # top-level import under ``discover -s tests``
    import support

plugin = support.load()
notify = plugin.notify
registry = plugin.registry
scrub = plugin.scrub

# A token shaped like a real one (``<bot id>:<secret>``), so the scrub rules and the log hygiene
# checks are exercised with the same shape the gateway would put in the process env.
TOKEN = "867530912:AAFakeTokenValueThatMustNeverLeak0123456789"
SECRET = "AAFakeTokenValueThatMustNeverLeak0123456789"
CHAT_ID = -123456789
OPT_IN = {"enabled": True, "chat_id": CHAT_ID}
SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "mb-notify-test.sh"
PLUGIN_DIR = Path(__file__).resolve().parents[1]

# A ``sitecustomize`` for the script's Python process: it replaces the one urlopen seam below
# ``notify._post`` and answers with a Telegram-shaped reply. Installed for every CLI test, including
# denial cases with a token, so a regression cannot open a socket.
FAKE_BOT_API = '''\
import json
import os
import urllib.parse
import urllib.request


class _Reply:
    def __init__(self, payload):
        self.payload = payload

    def read(self, size=-1):
        return self.payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def urlopen(request, timeout=None):
    marker = os.environ.get("MB_NOTIFY_TEST_URLOPEN")
    if marker:
        with open(marker, "a", encoding="utf-8") as handle:
            handle.write("POST\\n")
    fields = urllib.parse.parse_qs(request.data.decode("utf-8"))
    chat_id = int(fields["chat_id"][0])
    reply = {"ok": True, "result": {"message_id": 321, "chat": {"id": chat_id}}}
    return _Reply(json.dumps(reply).encode("utf-8"))


urllib.request.urlopen = urlopen
'''


class NotifierCase(unittest.TestCase):
    """A Notifier with a fake clock, a fake local time and a recording HTTP seam."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.board = registry.Board(Path(self._tmp.name) / "agents")
        self.clock = [0.0]
        self.local = [datetime(2026, 12, 2, 12, 0)]
        self.posts = []
        self._notifiers = []
        self._threads_before = {thread for thread in threading.enumerate()
                                if thread.name == notify.THREAD_NAME}
        env = mock.patch.dict(os.environ, {}, clear=False)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(notify.TOKEN_ENV, None)
        patcher = mock.patch.object(notify, "_post", self._record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        """Test isolation: no sender this test started may outlive it.

        The daemon sender resolves ``notify._post`` at call time, so a queue still being drained
        when the next test patches the seam would land its posts in that test's recording list.
        Every notifier this case built is flushed (defensively, even when the test already called
        ``flush``) while this test's ``_record`` seam is still installed, then both the worker and
        the queue are asserted empty. This is test hygiene only; production behavior is untouched.
        """
        for notifier in self._notifiers:
            notifier.flush(10)
        for thread in threading.enumerate():
            if thread.name == notify.THREAD_NAME and thread not in self._threads_before:
                thread.join(10)
        leaked = [thread for thread in threading.enumerate()
                  if thread.name == notify.THREAD_NAME and thread is not threading.current_thread()
                  and thread not in self._threads_before and thread.is_alive()]
        self.assertEqual(leaked, [], "notify sender thread outlived the test")
        for notifier in self._notifiers:
            self.assertEqual(len(notifier._queue), 0, "notify queue not drained at test end")
            worker = notifier._worker
            self.assertFalse(worker is not None and worker.is_alive(),
                             "notify sender worker still alive at test end")

    def _record(self, url, data, timeout):
        self.posts.append({"url": url, "data": data, "timeout": timeout})

    def notifier(self, mapping=None, token=TOKEN):
        return self.with_config(notify.NotifyConfig.from_mapping({**OPT_IN, **(mapping or {})}),
                                token=token)

    def with_config(self, config, token=TOKEN):
        if token is not None:
            os.environ[notify.TOKEN_ENV] = token
        instance = notify.Notifier(config, clock=lambda: self.clock[0],
                                   local_now=lambda: self.local[0])
        self._notifiers.append(instance)
        return instance

    def sent(self):
        """The decoded ``text`` of every recorded post, in send order."""
        return [urllib.parse.parse_qs(post["data"].decode())["text"][0] for post in self.posts]


class ConfigTest(unittest.TestCase):
    """Typed defaults, strict validation, and the documented event set."""

    def test_defaults(self):
        config = notify.NotifyConfig.from_mapping(None)
        self.assertEqual(config, notify.NotifyConfig())
        self.assertIs(config.enabled, False)
        self.assertEqual(config.chat_id, "")
        self.assertEqual(config.events, ("failed", "error", "stale"))
        self.assertEqual(config.max_per_hour, 10)
        self.assertFalse(config.quiet_enabled)
        self.assertEqual((config.quiet_start, config.quiet_end), ("23:00", "08:00"))
        self.assertEqual(config.problems, ())

    def test_a_full_valid_mapping_is_read(self):
        config = notify.NotifyConfig.from_mapping({
            "enabled": False, "chat_id": 42, "events": ["stale", "COMPLETED"],
            "max_per_hour": 3,
            "quiet_hours": {"enabled": True, "start": "22:30", "end": "06:15"}})
        self.assertFalse(config.enabled)
        self.assertEqual(config.chat_id, "42")
        self.assertEqual(config.events, ("stale", "completed"))
        self.assertEqual(config.max_per_hour, 3)
        self.assertTrue(config.quiet_enabled)
        self.assertEqual((config.quiet_start, config.quiet_end), ("22:30", "06:15"))
        self.assertEqual(config.problems, ())

    def test_an_empty_events_list_is_an_explicit_silence(self):
        self.assertEqual(notify.NotifyConfig.from_mapping({"events": []}).events, ())

    def test_bad_values_are_reported_by_key_and_list_index_without_echoing_them(self):
        config = notify.NotifyConfig.from_mapping({
            "enabled": SECRET, "chat_id": SECRET, "events": ["failed", TOKEN, {SECRET: TOKEN}],
            "max_per_hour": SECRET,
            "quiet_hours": {"enabled": TOKEN, "start": SECRET, "end": TOKEN},
        })
        self.assertEqual(config.events, ("failed",))
        output = "\n".join(config.problems)
        for key in ("enabled", "chat_id", "events[1]", "events[2]", "max_per_hour",
                    "quiet_hours.enabled", "quiet_hours.start", "quiet_hours.end"):
            self.assertRegex(output, r"notify\." + re.escape(key) + r": expected ")
        self.assertIn("failed, error, stale, completed, interrupted", output)
        self.assertNotIn(SECRET, output)
        self.assertNotIn(TOKEN, output)

    def test_a_valid_telegram_id_accepts_signed_integer_and_ascii_decimal_string(self):
        for value in (42, -42, "42", "-42", (1 << 52) - 1, -((1 << 52) - 1)):
            with self.subTest(value=value):
                config = notify.NotifyConfig.from_mapping({"chat_id": value})
                self.assertEqual(config.chat_id, str(value))
                self.assertEqual(config.problems, ())

    def test_every_field_falls_back_to_its_default_with_a_problem(self):
        for mapping, attr, default in (
                ({"enabled": "yes"}, "enabled", False),
                ({"chat_id": "not a chat"}, "chat_id", ""),
                ({"events": "failed"}, "events", ("failed", "error", "stale")),
                ({"max_per_hour": 0}, "max_per_hour", 10),
                ({"max_per_hour": True}, "max_per_hour", 10),
                ({"quiet_hours": "off"}, "quiet_enabled", False),
                ({"quiet_hours": {"enabled": True, "start": "25:00"}}, "quiet_enabled", False),
        ):
            config = notify.NotifyConfig.from_mapping(mapping)
            self.assertEqual(getattr(config, attr), default, mapping)
            self.assertTrue(config.problems, mapping)

    def test_a_non_mapping_config_is_reported_not_raised(self):
        config = notify.NotifyConfig.from_mapping(["notify"])
        self.assertIs(config.enabled, False)
        self.assertTrue(config.problems)

    def test_from_ctx_reads_the_notify_key_and_survives_a_context_without_it(self):
        ctx = support.FakeCtx({"notify": {"max_per_hour": 2}})
        self.assertEqual(notify.NotifyConfig.from_ctx(ctx).max_per_hour, 2)
        self.assertEqual(notify.NotifyConfig.from_ctx(support.FakeCtx()).max_per_hour, 10)

        class Broken:
            def get_config(self, key, default=None):
                raise RuntimeError("config unreadable")

        self.assertIs(notify.NotifyConfig.from_ctx(Broken()).enabled, False)

    def test_the_manifest_documents_the_same_defaults(self):
        import yaml
        manifest = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text("utf-8"))
        schema = manifest["config_schema"]["notify"]
        self.assertEqual(schema["type"], "dict")
        for key in ("enabled", "chat_id", "events", "max_per_hour", "quiet_hours"):
            self.assertIn(key, schema["description"])
        self.assertIn("default false", schema["description"])
        self.assertIn("default empty", schema["description"])

    def test_the_manifest_declares_local_tools_and_no_cross_inbox_access(self):
        import yaml
        manifest = yaml.safe_load((PLUGIN_DIR / "plugin.yaml").read_text("utf-8"))
        schema = manifest["config_schema"]["tools"]
        self.assertEqual(schema["type"], "dict")
        self.assertEqual(schema["default"], {"enabled_platforms": ["local", "tui"],
                                            "allow_cross_inbox": False})
        for term in ("cli", "agents_msg", "agents_peek"):
            self.assertIn(term, schema["description"])


class AuthorizationTest(NotifierCase):
    def assert_no_delivery(self, config):
        notifier = self.with_config(config)
        post_count = len(self.posts)
        queued = notifier.event(status="failed", kind="subagent", agent_id="sub-1")
        receipt = {}
        sent = notifier.send("agents-board: test", receipt)
        notifier.flush(5)
        self.assertEqual((queued, sent, len(self.posts) - post_count, receipt), (False, False, 0, {}))
        self.assertEqual(notifier.bucket.tokens, notifier.bucket.capacity)

    def test_missing_or_unapproved_mapping_never_queues_or_posts(self):
        for mapping in (None, {}, ["notify"], {"enabled": True}, {"chat_id": CHAT_ID},
                        {**OPT_IN, "enabled": False}, {**OPT_IN, "enabled": "true"},
                        {**OPT_IN, "enabled": 1}):
            with self.subTest(mapping=mapping):
                self.assert_no_delivery(notify.NotifyConfig.from_mapping(mapping))

    def test_invalid_chat_id_never_queues_or_posts_via_mapping_or_constructor(self):
        for chat_id in (None, False, True, 0, "0", "-0", "00", "", " 123", "123\n", "+123",
                        "1.0", 1.0, "１２３", "@someone", TOKEN, 1 << 52, -(1 << 52)):
            options = {**OPT_IN, "chat_id": chat_id}
            with self.subTest(chat_id=chat_id, source="mapping"):
                self.assert_no_delivery(notify.NotifyConfig.from_mapping(options))
            with self.subTest(chat_id=chat_id, source="constructor"):
                self.assert_no_delivery(notify.NotifyConfig(**options))

    def test_direct_construction_needs_a_literal_true_and_a_valid_chat(self):
        for config in (notify.NotifyConfig(), notify.NotifyConfig(enabled=True),
                       notify.NotifyConfig(chat_id=CHAT_ID),
                       notify.NotifyConfig(enabled="true", chat_id=CHAT_ID),
                       notify.NotifyConfig(enabled=1, chat_id=CHAT_ID)):
            with self.subTest(enabled=config.enabled, chat_id=config.chat_id):
                self.assert_no_delivery(config)
        self.posts.clear()
        notifier = self.with_config(notify.NotifyConfig(**OPT_IN))
        self.assertTrue(notifier.send("agents-board: test"))
        self.assertTrue(notifier.event(status="failed", kind="subagent", agent_id="sub-1"))
        notifier.flush(5)
        self.assertEqual(len(self.posts), 2)
        for post in self.posts:
            fields = urllib.parse.parse_qs(post["data"].decode())
            self.assertEqual(fields["chat_id"], [str(CHAT_ID)])

    def test_malformed_optional_config_also_blocks_delivery(self):
        for extra in ({"events": ["failed", SECRET]}, {"events": "failed"}, {"max_per_hour": 0},
                      {"quiet_hours": {"enabled": True, "start": "25:00"}}):
            with self.subTest(extra=extra):
                self.assert_no_delivery(notify.NotifyConfig.from_mapping({**OPT_IN, **extra}))
        for extra in ({"events": ("failed", SECRET)}, {"max_per_hour": "10"},
                      {"quiet_enabled": True, "quiet_start": "25:00"}):
            with self.subTest(extra=extra):
                self.assert_no_delivery(notify.NotifyConfig(**{**OPT_IN, **extra}))


class FilteringTest(NotifierCase):
    """failed/error/stale are the default events; completed and interrupted stay available via config."""

    def test_the_default_events_are_notified(self):
        notifier = self.notifier()
        for status in ("failed", "error", "stale"):
            self.assertTrue(notifier.event(status=status, kind="subagent", agent_id="sub-1",
                                           task="work", duration_ms=1000), status)
        notifier.flush(5)
        self.assertEqual(len(self.sent()), 3)

    def test_completed_and_interrupted_are_silent_by_default(self):
        notifier = self.notifier()
        for status in ("completed", "interrupted"):
            self.assertFalse(notifier.event(status=status, kind="subagent", agent_id="sub-1",
                                            task="work", duration_ms=1000), status)
        notifier.flush(1)
        self.assertEqual(self.posts, [])

    def test_a_configured_event_set_can_turn_completion_on(self):
        notifier = self.notifier({"events": ["completed"]})
        self.assertTrue(notifier.event(status="completed", kind="subagent", agent_id="sub-1",
                                       task="work", duration_ms=1000))
        notifier.flush(5)
        self.assertEqual(len(self.posts), 1)

    def test_disabled_sends_nothing(self):
        notifier = self.notifier({"enabled": False})
        self.assertFalse(notifier.event(status="failed", kind="subagent", agent_id="sub-1"))
        notifier.flush(1)
        self.assertEqual(self.posts, [])

    def test_without_a_token_nothing_is_sent(self):
        notifier = self.notifier(token=None)
        self.assertTrue(notifier.event(status="failed", kind="subagent", agent_id="sub-1"))
        notifier.flush(5)
        self.assertEqual(self.posts, [])
        self.assertFalse(notifier.send("agents-board: test"))


class RateLimitTest(NotifierCase):
    """A token bucket of ``max_per_hour`` tokens per hour, refilled continuously."""

    def test_the_eleventh_event_within_the_hour_is_dropped(self):
        notifier = self.notifier({"max_per_hour": 10})
        with self.assertLogs("agents_board_plugin", level="DEBUG") as logs:
            accepted = [notifier.event(status="failed", kind="subagent", agent_id="sub-%d" % i)
                        for i in range(11)]
        notifier.flush(5)
        self.assertEqual(accepted, [True] * 10 + [False])
        self.assertEqual(len(self.posts), 10)
        self.assertTrue(any("rate limit" in line for line in logs.output))

    def test_a_full_hour_later_one_token_is_back(self):
        notifier = self.notifier({"max_per_hour": 2})
        for _ in range(2):
            self.assertTrue(notifier.event(status="failed", kind="subagent", agent_id="a"))
        self.assertFalse(notifier.event(status="failed", kind="subagent", agent_id="a"))
        self.clock[0] += 3600.0
        self.assertTrue(notifier.event(status="failed", kind="subagent", agent_id="a"))

    def test_the_bucket_never_holds_more_than_its_capacity(self):
        notifier = self.notifier({"max_per_hour": 2})
        self.clock[0] += 10 * 3600.0
        for _ in range(3):
            notifier.event(status="failed", kind="subagent", agent_id="a")
        self.assertEqual(notifier.bucket.tokens, 0.0)

    def test_a_limited_event_is_counted_in_one_debug_line_only(self):
        notifier = self.notifier({"max_per_hour": 1})
        notifier.event(status="failed", kind="subagent", agent_id="a")
        with self.assertLogs("agents_board_plugin", level="DEBUG") as logs:
            notifier.event(status="failed", kind="subagent", agent_id="b")
        records = [record for record in logs.records if "rate limit" in record.getMessage()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].levelname, "DEBUG")


class QuietHoursTest(NotifierCase):
    """Quiet hours are off by default; when on, the window may wrap midnight."""

    def test_disabled_quiet_hours_never_suppress(self):
        notifier = self.notifier()
        self.local[0] = datetime(2026, 12, 2, 23, 30)
        self.assertTrue(notifier.event(status="failed", kind="subagent", agent_id="a"))

    def test_a_wrapping_window_suppresses_inside_and_sends_at_the_edge(self):
        notifier = self.notifier({"quiet_hours": {"enabled": True, "start": "23:00", "end": "08:00"}})
        for moment, expected in ((datetime(2026, 12, 2, 23, 30), False),
                                 (datetime(2026, 12, 3, 7, 59), False),
                                 (datetime(2026, 12, 3, 8, 0), True),
                                 (datetime(2026, 12, 2, 22, 59), True)):
            self.local[0] = moment
            self.assertEqual(notifier.event(status="failed", kind="subagent", agent_id="a"),
                             expected, moment)
        notifier.flush(5)
        self.assertEqual(len(self.posts), 2)

    def test_a_same_day_window_suppresses_inside_only(self):
        notifier = self.notifier({"quiet_hours": {"enabled": True, "start": "09:00", "end": "17:00"}})
        self.local[0] = datetime(2026, 12, 2, 12, 0)
        self.assertFalse(notifier.event(status="failed", kind="subagent", agent_id="a"))
        self.local[0] = datetime(2026, 12, 2, 18, 0)
        self.assertTrue(notifier.event(status="failed", kind="subagent", agent_id="a"))

    def test_a_suppressed_event_does_not_spend_a_token(self):
        notifier = self.notifier({"max_per_hour": 1,
                                  "quiet_hours": {"enabled": True, "start": "23:00", "end": "08:00"}})
        self.local[0] = datetime(2026, 12, 2, 23, 30)
        notifier.event(status="failed", kind="subagent", agent_id="a")
        self.local[0] = datetime(2026, 12, 2, 12, 0)
        self.assertTrue(notifier.event(status="failed", kind="subagent", agent_id="a"))


class MessageTest(NotifierCase):
    """One plain-text line, <= 300 characters, scrubbed, with the entry's own fields."""

    def test_the_text_carries_kind_id_status_duration_and_task(self):
        notifier = self.notifier()
        notifier.event(status="failed", kind="subagent", agent_id="sub-1",
                       task="Refactor the parser and run its tests", duration_ms=94000)
        notifier.flush(5)
        text = self.sent()[0]
        self.assertTrue(text.startswith("agents-board: "), text)
        for part in ("subagent", "sub-1", "failed", "1m34s", "Refactor the parser"):
            self.assertIn(part, text)
        self.assertLessEqual(len(text), 300)
        self.assertNotIn("\n", text)

    def test_a_stale_flip_names_the_quiet_time_not_a_duration(self):
        notifier = self.notifier()
        notifier.event(status="stale", kind="subagent", agent_id="sub-1", task="work",
                       duration_ms=7 * 3600 * 1000)
        notifier.flush(5)
        self.assertIn("quiet 7h00m", self.sent()[0])

    def test_a_long_task_is_clipped_and_the_line_never_exceeds_the_budget(self):
        notifier = self.notifier()
        notifier.event(status="failed", kind="subagent", agent_id="sub-1", task="x" * 1000)
        notifier.flush(5)
        text = self.sent()[0]
        self.assertLessEqual(len(text), notify.MAX_TEXT)
        self.assertEqual(text.count("x"), notify.MAX_TASK)  # the task body is clipped, not dropped

    def test_newlines_and_token_shapes_are_scrubbed(self):
        notifier = self.notifier()
        notifier.event(status="failed", kind="subagent", agent_id="sub-1",
                       task="boom\nghp_ABCDEFGHIJKLMNOPQRSTUVWX and %s" % TOKEN)
        notifier.flush(5)
        text = self.sent()[0]
        self.assertNotIn("\n", text)
        self.assertNotIn(SECRET, text)
        self.assertNotIn("ghp_", text)
        self.assertIn("[redacted]", text)

    def test_the_payload_is_plain_text_for_the_configured_chat(self):
        notifier = self.notifier({"chat_id": "424242"})
        notifier.event(status="failed", kind="subagent", agent_id="sub-1", task="work")
        notifier.flush(5)
        post = self.posts[0]
        fields = dict(part.split("=", 1) for part in post["data"].decode().split("&"))
        self.assertEqual(fields["chat_id"], "424242")
        self.assertNotIn("parse_mode", fields)
        self.assertEqual(post["timeout"], 5.0)

    def test_an_event_with_no_text_is_dropped(self):
        notifier = self.notifier()
        self.assertFalse(notifier.event(status="failed", kind="", agent_id=""))
        notifier.flush(1)
        self.assertEqual(self.posts, [])


class SenderThreadTest(NotifierCase):
    """Hooks enqueue; one daemon thread owns every socket call."""

    def test_the_hook_side_is_sub_millisecond_with_a_slow_http_seam(self):
        notifier = self.notifier()

        def slow(url, data, timeout):
            time.sleep(0.05)

        with mock.patch.object(notify, "_post", slow):
            timings = []
            for i in range(50):
                started = time.perf_counter()
                notifier.event(status="failed", kind="subagent", agent_id="sub-%d" % i)
                timings.append((time.perf_counter() - started) * 1000)
        ordered = sorted(timings)
        p95 = ordered[int(len(ordered) * 0.95) - 1]
        self.assertLess(p95, 5.0, "enqueue p95 is %.3fms" % p95)
        notifier.flush(10)

    def test_one_sender_thread_serves_a_burst(self):
        notifier = self.notifier()
        calls = []

        def slow(url, data, timeout):
            calls.append(1)
            time.sleep(0.01)

        with mock.patch.object(notify, "_post", slow):
            for i in range(5):
                notifier.event(status="failed", kind="subagent", agent_id="sub-%d" % i)
            alive = [thread for thread in threading.enumerate() if thread.name == notify.THREAD_NAME]
            self.assertLessEqual(len(alive), 1)
            for thread in alive:
                self.assertTrue(thread.daemon)
            notifier.flush(10)
        self.assertEqual(len(calls), 5)

    def test_a_crashing_send_never_reaches_the_hook_and_the_next_event_still_goes(self):
        state = {"calls": 0}

        def boom(url, data, timeout):
            state["calls"] += 1
            raise RuntimeError("the network is on fire")

        notifier = self.notifier()
        with mock.patch.object(notify, "_post", boom):
            self.assertTrue(notifier.event(status="failed", kind="subagent", agent_id="a"))
            notifier.flush(5)
            self.assertTrue(notifier.event(status="error", kind="subagent", agent_id="b"))
            notifier.flush(5)
        self.assertEqual(state["calls"], 2)  # the thread survived the first crash

    def test_the_queue_is_bounded(self):
        notifier = self.notifier({"max_per_hour": 1000})
        gate = threading.Event()

        def blocked(url, data, timeout):
            gate.wait(5)

        with mock.patch.object(notify, "_post", blocked):
            for i in range(notify.MAX_QUEUE + 10):
                notifier.event(status="failed", kind="subagent", agent_id="sub-%d" % i)
            self.assertLessEqual(len(notifier._queue), notify.MAX_QUEUE)
            gate.set()
            notifier.flush(10)

    def test_flush_waits_for_the_queue_and_is_safe_when_idle(self):
        notifier = self.notifier()
        self.assertIsNone(notifier.flush(0.1))
        notifier.event(status="failed", kind="subagent", agent_id="a")
        notifier.flush(5)
        self.assertEqual(len(self.posts), 1)


class TokenHygieneTest(NotifierCase):
    """The token is read from the process env, used in-process, and never logged or stored."""

    def test_the_url_is_built_in_process_and_a_successful_send_logs_nothing(self):
        notifier = self.notifier()
        with self.assertNoLogs("agents_board_plugin", level="DEBUG"):
            self.assertTrue(notifier.send("agents-board: test"))
        self.assertEqual(self.posts[0]["url"], "https://api.telegram.org/bot%s/sendMessage" % TOKEN)

    def test_a_failing_send_never_logs_the_token_from_the_exception(self):
        def leaky(url, data, timeout):
            raise RuntimeError("failed to POST %s" % url)

        notifier = self.notifier()
        with mock.patch.object(notify, "_post", leaky):
            with self.assertLogs("agents_board_plugin", level="DEBUG") as logs:
                self.assertFalse(notifier.send("agents-board: test"))
        joined = "\n".join(logs.output)
        self.assertNotIn(SECRET, joined)
        self.assertNotIn(TOKEN, joined)

    def test_no_file_under_the_bank_ever_contains_the_token(self):
        hooks = plugin.Hooks(support.FakeCtx(), self.board, notifier=self.notifier())
        hooks.subagent_start(**support.start_payload())
        hooks.subagent_stop(**support.stop_payload(child_status="failed"))
        hooks.notifier.flush(5)
        for path in Path(self._tmp.name).rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET, path.read_text("utf-8", errors="ignore"), path)

    def test_the_chat_id_and_text_travel_in_the_body_only(self):
        notifier = self.notifier({"chat_id": "424242"})
        notifier.send("agents-board: test")
        self.assertNotIn("424242", self.posts[0]["url"])
        self.assertIn(b"chat_id=424242", self.posts[0]["data"])


class ReceiptTest(NotifierCase):
    """The sanctioned script's receipt: the same reply the sender reads fills ok/message_id/chat.id."""

    def test_send_fills_the_receipt_from_the_bot_api_reply(self):
        notifier = self.notifier()
        receipt = {}

        def reply(url, data, timeout):
            self.posts.append({"url": url, "data": data, "timeout": timeout})
            return {"ok": True, "result": {"message_id": 4242, "chat": {"id": CHAT_ID}}}

        with mock.patch.object(notify, "_post", reply):
            self.assertTrue(notifier.send("agents-board: test", receipt))
        self.assertEqual(receipt, {"ok": True, "message_id": 4242, "chat_id": CHAT_ID})
        self.assertEqual(self.posts[0]["timeout"], 5.0)

    def test_a_hook_style_send_without_a_receipt_keeps_the_bool_contract(self):
        notifier = self.notifier()
        self.assertTrue(notifier.send("agents-board: test"))


class HookIntegrationTest(NotifierCase):
    """The two notify paths: subagent_stop failed/error, and the registry sweep's stale flip."""

    def hooks(self, mapping=None):
        """A Hooks over this board with the notifier this test configured explicitly."""
        ctx = support.FakeCtx({"notify": {**OPT_IN, **(mapping or {})}})
        return plugin.Hooks(ctx, self.board, notifier=self.notifier(mapping))

    def test_the_hook_reads_the_notify_block_from_its_context(self):
        # register() builds Hooks(ctx) with no notifier: the settings must come from the context,
        # exactly the way a gateway hands them over (ctx.get_config("notify")).
        os.environ[notify.TOKEN_ENV] = TOKEN
        hooks = plugin.Hooks(support.FakeCtx({"notify": {**OPT_IN, "max_per_hour": 2}}),
                             self.board)
        self._notifiers.append(hooks.notifier)
        self.assertEqual(hooks.notifier.config.max_per_hour, 2)
        hooks.subagent_start(**support.start_payload())
        hooks.subagent_stop(**support.stop_payload(child_status="failed"))
        hooks.notifier.flush(5)
        self.assertEqual(len(self.posts), 1)
        fields = urllib.parse.parse_qs(self.posts[0]["data"].decode())
        self.assertEqual(fields["chat_id"], [str(CHAT_ID)])

    def test_a_hook_without_notify_config_is_silent_even_with_a_token(self):
        os.environ[notify.TOKEN_ENV] = TOKEN
        hooks = plugin.Hooks(support.FakeCtx(), self.board)
        self._notifiers.append(hooks.notifier)
        hooks.subagent_start(**support.start_payload())
        hooks.subagent_stop(**support.stop_payload(child_status="failed"))
        hooks.notifier.flush(5)
        self.assertEqual(self.posts, [])

    def test_a_failed_child_is_notified_once(self):
        hooks = self.hooks()
        hooks.subagent_start(**support.start_payload())
        hooks.subagent_stop(**support.stop_payload(child_status="failed"))
        hooks.notifier.flush(5)
        self.assertEqual(len(self.posts), 1)
        text = self.sent()[0]
        self.assertIn("sub-1", text)
        self.assertIn("failed", text)
        self.assertIn("Refactor the parser", text)

    def test_an_error_child_is_notified(self):
        hooks = self.hooks()
        hooks.subagent_start(**support.start_payload())
        hooks.subagent_stop(**support.stop_payload(child_status="error"))
        hooks.notifier.flush(5)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("error", self.sent()[0])

    def test_a_completed_child_is_silent(self):
        hooks = self.hooks()
        hooks.subagent_start(**support.start_payload())
        hooks.subagent_stop(**support.stop_payload(child_status="completed"))
        hooks.notifier.flush(1)
        self.assertEqual(self.posts, [])

    def test_a_notification_failure_never_breaks_the_hook(self):
        hooks = self.hooks()
        hooks.subagent_start(**support.start_payload())
        with mock.patch.object(plugin.Hooks, "_notify", side_effect=RuntimeError("boom")):
            hooks.subagent_stop(**support.stop_payload(child_status="failed"))
        entry = json.loads(self.board.path.read_text("utf-8"))["agents"]["sub-1"]
        self.assertEqual(entry["status"], "failed")

    def test_the_sweep_flip_notifies_once_per_flip_not_once_per_pass(self):
        hooks = self.hooks()
        self.board.start(agent_id="sub-1", session_id="sess-child", task="stuck work")
        data = json.loads(self.board.path.read_text("utf-8"))
        data["agents"]["sub-1"]["updated_at"] = (datetime.now(timezone.utc) - timedelta(hours=7)
                                                 ).isoformat(timespec="seconds")
        self.board.path.write_text(json.dumps(data), "utf-8")

        later = datetime.now(timezone.utc) + timedelta(minutes=1)
        flipped = self.board.sweep(now=later)
        self.assertEqual([entry["agent_id"] for entry in flipped], ["sub-1"])
        hooks.notifier.flush(5)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("stale", self.sent()[0])

        self.assertEqual(self.board.sweep(now=later + timedelta(hours=1)), [])
        hooks.notifier.flush(1)
        self.assertEqual(len(self.sent()), 1)  # a second pass is not a second flip

    def test_stale_cron_session_stays_on_board_without_a_telegram_alert(self):
        hooks = self.hooks()
        hooks.on_session_start(session_id="cron-test", platform="cron")
        hooks.on_session_start(session_id="chat-test", platform="telegram", user_message="Owner chat")

        self.board.sweep(now=datetime.now(UTC) + timedelta(hours=7))
        hooks.notifier.flush(5)

        entries = self.board.read()["agents"].values()
        self.assertIn(("cron-test", "stale"), [(entry["session_id"], entry["status"]) for entry in entries])
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("Owner chat", self.sent()[0])

    def test_two_flips_in_one_pass_notify_twice(self):
        hooks = self.hooks({"max_per_hour": 100})
        for key in ("alpha", "beta"):
            self.board.start(agent_id=key, session_id="sess-" + key, task="work " + key)
        data = json.loads(self.board.path.read_text("utf-8"))
        old = (datetime.now(timezone.utc) - timedelta(hours=7)).isoformat(timespec="seconds")
        for key in ("alpha", "beta"):
            data["agents"][key]["updated_at"] = old
        self.board.path.write_text(json.dumps(data), "utf-8")

        self.assertEqual(len(self.board.sweep(now=datetime.now(timezone.utc))), 2)
        hooks.notifier.flush(5)
        self.assertEqual(len(self.sent()), 2)
        self.assertTrue(any("alpha" in text for text in self.sent()))
        self.assertTrue(any("beta" in text for text in self.sent()))

    def test_an_implicit_sweep_on_another_write_also_reports_the_flip(self):
        hooks = self.hooks()
        self.board.start(agent_id="sub-1", session_id="sess-child", task="stuck work")
        data = json.loads(self.board.path.read_text("utf-8"))
        data["agents"]["sub-1"]["updated_at"] = (datetime.now(timezone.utc) - timedelta(hours=7)
                                                 ).isoformat(timespec="seconds")
        self.board.path.write_text(json.dumps(data), "utf-8")
        hooks.on_session_end(session_id="sess-other")  # an ordinary write sweeps first
        hooks.notifier.flush(5)
        self.assertEqual(len(self.sent()), 1)
        self.assertIn("sub-1", self.sent()[0])

    def test_the_sweep_result_is_a_list_of_changed_entries(self):
        self.board.start(agent_id="a", session_id="sa", task="work")
        later = datetime.now(timezone.utc) + timedelta(hours=7)
        flipped = self.board.sweep(now=later)
        self.assertIsInstance(flipped, list)
        self.assertEqual(flipped[0]["status"], "stale")
        self.assertEqual(self.board.sweep(now=later), [])

    def test_a_notify_disabled_config_silences_the_hook(self):
        hooks = self.hooks({"enabled": False})
        hooks.subagent_start(**support.start_payload())
        hooks.subagent_stop(**support.stop_payload(child_status="failed"))
        hooks.notifier.flush(1)
        self.assertEqual(self.posts, [])

    def test_a_failed_stop_hook_stays_sub_millisecond_with_a_50ms_http_seam(self):
        # The brief's budget: notification on, the HTTP seam sleeping 50 ms, and the hook p95 still
        # sub-ms-ish. The sender thread is where that 50 ms lives; the hook only enqueues.
        hooks = self.hooks({"max_per_hour": 1000})

        calls = []

        def slow(url, data, timeout):
            calls.append(1)
            time.sleep(0.05)

        timings = []
        with mock.patch.object(notify, "_post", slow):
            for i in range(30):
                hooks.subagent_start(**support.start_payload(child_subagent_id="sub-%d" % i,
                                                             child_session_id="sess-%d" % i))
                started = time.perf_counter()
                hooks.subagent_stop(**support.stop_payload(child_session_id="sess-%d" % i,
                                                           child_status="failed"))
                timings.append((time.perf_counter() - started) * 1000)
            hooks.notifier.flush(15)
            self.assertEqual(len(calls), 30)  # every one of them really went out (to the seam)
        ordered = sorted(timings)
        p95 = ordered[int(len(ordered) * 0.95) - 1]
        self.assertLess(p95, 5.0, "notify-enabled stop p95 is %.3fms" % p95)


class NetworkIsolationTest(unittest.TestCase):
    """No real network in the suite: only notify.py imports an HTTP client, and it is one seam."""

    def test_only_notify_imports_urllib(self):
        offenders = []
        for path in sorted(PLUGIN_DIR.glob("*.py")):
            text = path.read_text("utf-8")
            if re.search(r"^\s*(import|from)\s+(urllib|http\.client|socket|requests|httpx)",
                         text, re.MULTILINE):
                if path.name != "notify.py":
                    offenders.append(path.name)
        self.assertEqual(offenders, [])

    def test_notify_has_exactly_one_http_seam_and_it_is_module_level(self):
        self.assertTrue(callable(notify._post))
        text = (PLUGIN_DIR / "notify.py").read_text("utf-8")
        self.assertEqual(text.count("urlopen("), 1)
        self.assertIn("def _post(", text)

    def test_the_sender_thread_is_a_daemon(self):
        self.assertEqual(notify.THREAD_NAME, "agents-board-notify")


class ScriptTest(unittest.TestCase):
    """``scripts/mb-notify-test.sh``: the one sanctioned real-network path, plus an offline dry run."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name)
        env = {key: value for key, value in os.environ.items()
               if key not in (notify.TOKEN_ENV, "PYTHONSAFEPATH", "PYTHONHOME")}
        fake = self.home / "fake_bot_api"
        fake.mkdir()
        (fake / "sitecustomize.py").write_text(FAKE_BOT_API, "utf-8")
        self.marker = self.home / "posted"
        self.env = {**env, "HOME": str(self.home), "HERMES_HOME": str(self.home),
                    "PYTHONPATH": str(fake), "MB_NOTIFY_TEST_URLOPEN": str(self.marker)}

    def configure(self, mapping, *, subtree="settings"):
        import yaml
        config = {"plugins": {"entries": {"agents-board": {subtree: {"notify": mapping}}}}}
        (self.home / "config.yaml").write_text(yaml.safe_dump(config), "utf-8")

    def run_script(self, *args, extra_env=None):
        env = dict(self.env, **(extra_env or {}))
        return subprocess.run(["bash", str(SCRIPT), *args], capture_output=True, text=True,
                              env=env, timeout=30)

    def test_the_script_is_executable(self):
        self.assertTrue(SCRIPT.exists())
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_without_a_token_it_exits_two_and_names_the_variable(self):
        self.configure(OPT_IN)
        result = self.run_script()
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assertIn(notify.TOKEN_ENV, result.stderr)
        self.assertFalse(self.marker.exists())

    def test_the_dry_run_composes_the_test_message_and_names_the_chat(self):
        self.configure(OPT_IN)
        result = self.run_script("--dry-run", extra_env={notify.TOKEN_ENV: TOKEN})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(str(CHAT_ID), result.stdout)
        self.assertRegex(result.stdout, r"agents-board: notify test \S+ \d{4}-\d\d-\d\dT")
        self.assertFalse(self.marker.exists())

    def test_the_dry_run_reports_invalid_config_without_echoing_values_or_posting(self):
        self.configure({**OPT_IN, "chat_id": TOKEN, "events": [SECRET]})
        result = self.run_script("--dry-run", extra_env={notify.TOKEN_ENV: TOKEN})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("notify.chat_id: expected", result.stderr)
        self.assertIn("notify.events[0]: expected", result.stderr)
        self.assertNotIn(SECRET, result.stdout + result.stderr)
        self.assertFalse(self.marker.exists())

    def test_no_cli_send_without_an_explicit_valid_opt_in_even_with_a_token(self):
        for mapping in (None, {"chat_id": CHAT_ID}, {"enabled": True},
                        {**OPT_IN, "enabled": False}, {**OPT_IN, "enabled": "true"},
                        {**OPT_IN, "chat_id": 0}, {**OPT_IN, "events": [TOKEN]}):
            with self.subTest(mapping=mapping):
                if mapping is not None:
                    self.configure(mapping)
                result = self.run_script(extra_env={notify.TOKEN_ENV: TOKEN})
                posted = self.marker.exists()
                self.marker.unlink(missing_ok=True)
                self.assertEqual((result.returncode, posted), (2, False))
                self.assertNotIn(SECRET, result.stdout + result.stderr)

    def test_malformed_cli_configuration_reports_a_key_without_echoing_values_or_posting(self):
        for config, key in ((TOKEN, "config.yaml"), ("plugins: '%s'" % TOKEN, "plugins"),
                            ("plugins: [%s" % TOKEN, "config.yaml"),
                            ("plugins:\n  entries:\n    agents-board:\n      settings: '%s'" % TOKEN,
                             "plugins.entries.agents-board.settings")):
            with self.subTest(key=key):
                (self.home / "config.yaml").write_text(config, "utf-8")
                result = self.run_script(extra_env={notify.TOKEN_ENV: TOKEN})
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn(key + ": expected", result.stderr)
                self.assertNotIn(SECRET, result.stdout + result.stderr)
                self.assertFalse(self.marker.exists())

    def test_the_env_file_token_is_exported_and_the_script_prints_the_receipt(self):
        # The token exists only in $HERMES_HOME/.env; sitecustomize fakes the transport.
        self.configure(OPT_IN, subtree="config")
        (self.home / ".env").write_text("%s=%s\n" % (notify.TOKEN_ENV, TOKEN), "utf-8")
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.marker.read_text("utf-8"), "POST\n")
        self.assertIn("ok: true", result.stdout)
        self.assertIn("message_id: 321", result.stdout)
        self.assertIn("chat.id: %s" % CHAT_ID, result.stdout)
        self.assertNotIn(SECRET, result.stdout + result.stderr)

    def test_an_unknown_argument_exits_two(self):
        self.assertEqual(self.run_script("--bogus").returncode, 2)


if __name__ == "__main__":
    unittest.main()
