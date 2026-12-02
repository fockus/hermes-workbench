"""Secret hygiene: no token-like string reaches board.json or AGENTS-BOARD.md."""

import json
import re
import tempfile
import unittest
from pathlib import Path

try:  # package import under ``unittest discover`` from the plugin root
    from . import support
except ImportError:  # top-level import under ``discover -s tests``
    import support

plugin = support.load()
scrub = plugin.scrub.scrub
clean = plugin.scrub.clean

TELEGRAM = "123456789:AAHfake-token_part-000000000000000000"
GITHUB = "gho_16C7e42F292c6912E7710c838347Ae178B4a"
PAT = "github_pat_11ABCDEFG0123456789_abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGH"
HEX = "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08"


class ScrubTest(unittest.TestCase):
    def test_telegram_bot_token_is_redacted(self):
        self.assertEqual(scrub("token %s here" % TELEGRAM), "token [redacted] here")

    def test_github_oauth_token_is_redacted(self):
        self.assertEqual(scrub("use %s" % GITHUB), "use [redacted]")

    def test_github_pat_is_redacted(self):
        self.assertEqual(scrub("use %s" % PAT), "use [redacted]")

    def test_long_hex_is_redacted(self):
        self.assertEqual(scrub("sha %s." % HEX), "sha [redacted].")

    def test_ordinary_text_is_untouched(self):
        text = "Refactor the parser; tests 42 pass in 3.5s (commit abc123)."
        self.assertEqual(scrub(text), text)

    def test_clean_collapses_whitespace_and_clips(self):
        self.assertEqual(clean("  a\n\tb  ", 10), "a b")
        self.assertEqual(clean("x" * 500, 200), "x" * 200)

    def test_clean_scrubs_before_it_clips(self):
        # A token cut at the limit would leave a readable prefix: redaction must happen before the clip,
        # so the 200-character window holds the marker and never the token itself.
        stored = clean("x" * 195 + " " + TELEGRAM, 200)
        self.assertEqual(len(stored), 200)
        self.assertNotIn("123456789", stored)
        self.assertNotIn("AAHfake", stored)
        self.assertIn("[red", stored)

    def test_stored_fields_are_scrubbed(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            board = plugin.registry.Board(Path(tmp) / "agents")
            hooks = plugin.Hooks(support.FakeCtx(), board)
            hooks.subagent_start(**support.start_payload(
                child_goal="Fix auth with token %s and %s" % (TELEGRAM, GITHUB)))
            hooks.subagent_stop(**support.stop_payload(
                child_summary="pushed with %s and %s" % (PAT, HEX)))
            board_text = board.path.read_text("utf-8")
            render_text = board.render_path.read_text("utf-8")
        for secret in (TELEGRAM, GITHUB, PAT, HEX, "123456789", "gho_", "github_pat_", HEX[:16]):
            self.assertNotIn(secret, board_text)
            self.assertNotIn(secret, render_text)
        self.assertIn("[redacted]", json.loads(board_text)["agents"]["sub-1"]["task"])


BOT_ID = "7123456789"
BOT_SECRET = "AAH9dQ_realisticsecret34chars"
BOT_URL = "https://api.telegram.org/bot" + BOT_ID + ":" + BOT_SECRET + "/sendMessage"
PROFILE_TOKEN = "gho_" + "P1r2o3f4i5l6e7T8o9k0eN"  # carried by the profile field only
GH_CLASSIC = "ghp_" + "a1B2c3D4e5F6g7H8i9J0"
SK_KEY = "sk-proj-A1b2C3d4E5f6G7h8I9j0K1l2"
GH_APP = "ghs_" + "a1B2c3D4e5F6g7H8i9J0kLmN"
GH_USER = "ghu_" + "Z9y8X7w6V5u4T3s2R1q0pO"
GH_REFRESH = "ghr_" + "Q1w2E3r4T5y6U7i8O9p0aB"


class ScrubBypassTest(unittest.TestCase):
    """G1: every token shape is redacted wherever it sits, including glued to a prefix."""

    def test_bot_api_url_is_redacted(self):
        # The bot id is glued to the literal "bot" in the URL: a lookbehind before the id fails here.
        scrubbed = scrub(BOT_URL)
        self.assertNotIn(BOT_ID, scrubbed)
        self.assertNotIn(BOT_SECRET, scrubbed)
        self.assertEqual(scrubbed, "https://api.telegram.org/bot[redacted]/sendMessage")

    def test_hex_glued_before_a_token_is_redacted_without_a_secret_remainder(self):
        text = "0123456789abcdef" * 2 + BOT_ID + ":" + BOT_SECRET  # 32-hex run glued to the token
        scrubbed = scrub(text)
        self.assertNotIn(BOT_SECRET, scrubbed)
        self.assertIsNone(re.search(r":[A-Za-z0-9_-]{20,}", scrubbed))

    def test_long_hex_glued_before_a_token_is_redacted_without_a_secret_remainder(self):
        text = "A" * 190 + BOT_ID + ":" + BOT_SECRET
        scrubbed = scrub(text)
        self.assertNotIn(BOT_SECRET, scrubbed)
        self.assertIsNone(re.search(r":[A-Za-z0-9_-]{20,}", scrubbed))

    def test_classic_github_pat_is_redacted(self):
        self.assertEqual(scrub("use %s now" % GH_CLASSIC), "use [redacted] now")

    def test_github_app_installation_token_is_redacted(self):
        self.assertEqual(scrub("clone with %s" % GH_APP), "clone with [redacted]")

    def test_github_user_to_server_token_is_redacted(self):
        self.assertEqual(scrub("header %s here" % GH_USER), "header [redacted] here")

    def test_github_refresh_token_is_redacted(self):
        self.assertEqual(scrub("refresh %s." % GH_REFRESH), "refresh [redacted].")

    def test_sk_api_key_is_redacted(self):
        self.assertEqual(scrub("key=%s;" % SK_KEY), "key=[redacted];")

    def test_clip_boundary_never_leaves_a_readable_fragment(self):
        for offset in range(194, 202):  # the token itself starts at the 200-character clip boundary
            stored = clean("x" * offset + BOT_ID + ":" + BOT_SECRET, 200)
            self.assertLessEqual(len(stored), 200)
            self.assertNotIn(BOT_ID, stored)
            self.assertNotIn(BOT_SECRET, stored)
            self.assertIsNone(re.search(r":[A-Za-z0-9_-]{20,}", stored), "offset %d: %r" % (offset, stored))
            self.assertIsNone(re.search(r"[0-9]{6,}", stored), "offset %d: %r" % (offset, stored))

    def test_new_token_shapes_are_scrubbed_on_the_board_and_the_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            board = plugin.registry.Board(Path(tmp) / "agents")
            hooks = plugin.Hooks(support.FakeCtx(), board)
            hooks.subagent_start(**support.start_payload(
                child_goal="clone with %s then call %s" % (GH_CLASSIC, BOT_URL)))
            hooks.subagent_stop(**support.stop_payload(child_summary="used %s" % SK_KEY))
            board_text = board.path.read_text("utf-8")
            render_text = board.render_path.read_text("utf-8")
        for secret in (GH_CLASSIC, BOT_URL, BOT_ID, BOT_SECRET, SK_KEY):
            self.assertNotIn(secret, board_text)
            self.assertNotIn(secret, render_text)
        self.assertIn("[redacted]", board_text)
        self.assertIn("[redacted]", render_text)


class _TokenCtx(support.FakeCtx):
    """A plugin context whose surface name and profile name carry secrets: both fields are scrubbed."""

    profile_name = "profile " + PROFILE_TOKEN

    def session_surface(self):
        return "telegram " + BOT_ID + ":" + BOT_SECRET


class FieldScrubTest(unittest.TestCase):
    """Every free-text field the board stores is scrubbed, not only task and summary."""

    def test_a_token_in_role_platform_and_project_never_reaches_board_json(self):
        token = BOT_ID + ":" + BOT_SECRET
        with tempfile.TemporaryDirectory() as tmp:
            board = plugin.registry.Board(Path(tmp) / "agents")
            hooks = plugin.Hooks(_TokenCtx(), board)
            hooks.subagent_start(**support.start_payload(
                child_role="leaf " + GH_APP, project=GH_USER,
                child_goal="plain goal", transcript_path="/logs/" + token + ".log",
                step_path="/logs/" + GH_REFRESH + ".json"))
            hooks.on_session_open(session_id="sess-1", platform=token)
            board_text = board.path.read_text("utf-8")
            render_text = board.render_path.read_text("utf-8")
        stored = json.loads(board_text)["agents"]["sub-1"]
        for field in ("role", "platform", "profile", "project", "transcript_path", "step_path"):
            self.assertIn("[redacted]", stored[field], field)
        for secret in (GH_APP, GH_USER, GH_REFRESH, PROFILE_TOKEN, token, BOT_ID, BOT_SECRET):
            self.assertNotIn(secret, board_text)
            self.assertNotIn(secret, render_text)


TELEGRAM_TOKEN = BOT_ID + ":" + BOT_SECRET
SK_GLUED = "sk-" + "a1B2c3D4e5F6g7H8i9J0kLmN"
TOKEN_PREFIXES = ("ghp_", "gho_", "ghs_", "ghu_", "ghr_", "github_pat_", "sk-")
SECRET_PARTS = (BOT_ID, BOT_SECRET, GH_CLASSIC, GH_APP, GH_USER, GH_REFRESH, SK_GLUED)

# Every case is a token shape glued in front of another (and, for half of them, glued to a word with
# an underscore): the exact compositions that a single alternation leaked.
CONCAT_CASES = (
    ("ghs_ + telegram, underscore-glued", "log_" + "ghs_" + TELEGRAM_TOKEN, "log_[redacted]"),
    ("ghp_ + telegram, word-glued", "log" + "ghp_" + TELEGRAM_TOKEN, "log[redacted]"),
    ("ghu_ + classic PAT, underscore-glued", "log_" + "ghu_" + GH_CLASSIC, "log_[redacted]"),
    ("ghr_ + sk- key, underscore-glued", "log_" + "ghr_" + SK_GLUED, "log_[redacted]"),
    ("github_pat_ + telegram, word-glued", "log" + "github_pat_" + TELEGRAM_TOKEN, "log[redacted]"),
    ("sk- + telegram, underscore-glued", "log_" + "sk-" + TELEGRAM_TOKEN, "log_[redacted]"),
    ("gho_ + refresh token, underscore-glued", "log_" + "gho_" + GH_REFRESH, "log_[redacted]"),
    ("ghp_ + classic PAT, word-glued", "log" + "ghp_" + GH_CLASSIC, "log[redacted]"),
)


class ScrubConcatenationTest(unittest.TestCase):
    """J1: a token glued in front of another must not shield the second one's secret.

    ``re.sub`` scans left to right by position. With the Telegram alternative inside the same
    alternation as ``ghs_[A-Za-z0-9]+``, ``ghs_<bot id>:<secret>`` matched the GitHub shape at
    position 0, consumed the bot id, and the Telegram alternative never ran inside that span. One
    compiled pattern per shape, applied in a strict order — Telegram first, then the named prefixes,
    then bare hex — loops to a fixpoint that removes the whole concatenation.
    """

    def test_each_concatenation_scrubs_to_the_marker(self):
        for label, text, expected in CONCAT_CASES:
            with self.subTest(case=label):
                self.assertEqual(scrub(text), expected)

    def test_no_fragment_survives_and_the_result_is_a_fixpoint(self):
        for label, text, _expected in CONCAT_CASES:
            scrubbed = scrub(text)
            with self.subTest(case=label):
                self.assertEqual(scrub(scrubbed), scrubbed)  # no shape is left to match again
                for prefix in TOKEN_PREFIXES:
                    self.assertNotIn(prefix, scrubbed)
                for part in SECRET_PARTS:
                    self.assertNotIn(part, scrubbed)
                self.assertIsNone(re.search(r"[0-9]{6,}:[A-Za-z0-9_-]{20,}", scrubbed))

    def test_concatenations_never_reach_the_board_or_the_render(self):
        blobs = [text for _label, text, _expected in CONCAT_CASES]
        with tempfile.TemporaryDirectory() as tmp:
            board = plugin.registry.Board(Path(tmp) / "agents")
            hooks = plugin.Hooks(_TokenCtx(), board)
            hooks.subagent_start(**support.start_payload(
                child_role=blobs[0],
                child_goal=" ".join(blobs[1:4]),
                project=blobs[4],
                transcript_path="/logs/" + blobs[5] + ".log",
                step_path="/logs/" + blobs[6] + ".json"))
            hooks.subagent_stop(**support.stop_payload(child_summary=blobs[7]))
            board_text = board.path.read_text("utf-8")
            render_text = board.render_path.read_text("utf-8")
        for part in SECRET_PARTS:
            self.assertNotIn(part, board_text)
            self.assertNotIn(part, render_text)
        for prefix in TOKEN_PREFIXES:
            self.assertNotIn(prefix, board_text)
            self.assertNotIn(prefix, render_text)


if __name__ == "__main__":
    unittest.main()
