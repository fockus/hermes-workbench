"""Inbox persistence and the standalone read/confirm contract."""

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

try:
    from . import support
except ImportError:
    import support

inbox = support.load().inbox
STAMP = b"2026-12-02T10:00:00+00:00"
RECIPIENT = "receiver"


class InboxReworkTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "agents"
        self.box = inbox.Inbox(self.root)
        self.path = self.box.path(RECIPIENT)

    def seed(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(data)

    def send(self, message):
        return self.box.append(RECIPIENT, "sender", message)

    @staticmethod
    def texts(records):
        return [r["text"] for r in records]

    def test_short_os_writes_are_retried_until_the_whole_record_is_stored(self):
        write = os.write
        with mock.patch.object(inbox.os, "write", side_effect=lambda fd, data: write(fd, data[:7])):
            record = self.send("A complete café update")
        self.assertEqual(self.box.read(RECIPIENT), ([record], 0))

    def test_zero_write_fails_and_the_next_record_is_readable(self):
        with mock.patch.object(inbox.os, "write", return_value=0):
            with self.assertRaises(OSError):
                self.send("Not written")
        delivered = self.send("Written after disk recovery")
        self.assertEqual(self.box.read(RECIPIENT), ([delivered], 0))

    def test_a_short_write_then_failure_does_not_deliver_a_valid_looking_prefix(self):
        write = os.write
        called = False

        def partial(fd, data):
            nonlocal called
            if not called:
                called = True
                return write(fd, data[:-6])
            raise OSError("simulated disk failure")

        with mock.patch.object(inbox.os, "write", side_effect=partial):
            with self.assertRaises(OSError):
                self.send("Long enough to leave visible text")
        self.send("Written after disk recovery")
        scan = self.box.scan(RECIPIENT)
        self.assertEqual(self.texts(scan.records), ["Written after disk recovery"])
        self.assertEqual(scan.skipped, 1)

    def test_a_changed_payload_is_not_delivered_even_if_it_remains_valid_utf8(self):
        self.send("Draft")
        self.seed(self.path.read_bytes().replace(b"Draft", b"Final"))
        self.send("Next message")
        scan = self.box.scan(RECIPIENT)
        self.assertEqual(self.texts(scan.records), ["Next message"])
        self.assertEqual(scan.skipped, 1)

    def test_an_upgrade_keeps_complete_legacy_lines_but_does_not_complete_a_torn_tail(self):
        self.seed(STAMP + b" sender -> old complete\n\n" + STAMP + b" sender -> unfinished")
        self.send("New format")
        scan = self.box.scan(RECIPIENT)
        self.assertEqual(self.texts(scan.records), ["old complete", "New format"])
        self.assertEqual(scan.skipped, 1)

    def test_complete_segments_require_strict_utf8_and_the_full_bounded_envelope(self):
        self.seed(STAMP + b" sender -> invalid UTF-8 \xff\n"
                  + STAMP + b" other sender -> not one sender token\n"
                  + STAMP + b"junk sender -> malformed timestamp\n"
                  + STAMP + b" sender -> " + b"x" * (inbox.MAX_MESSAGE + 1) + b"\n"
                  + STAMP + b" sender -> normal text\n")
        scan = self.box.scan(RECIPIENT)
        self.assertEqual(self.texts(scan.records), ["normal text"])
        self.assertEqual(scan.skipped, 4)

    def test_overlong_fragment_spanning_read_windows_does_not_block_the_next_record(self):
        self.seed(b"x" * (inbox.MAX_READ_BYTES * 3))
        self.send("Visible after the long fragment")
        scan = self.box.scan(RECIPIENT)
        self.assertEqual(self.texts(scan.records), ["Visible after the long fragment"])
        self.assertEqual(scan.end, self.path.stat().st_size)
        self.assertEqual(scan.skipped, 1)

    def test_consumed_overlong_fragment_cannot_turn_its_suffix_into_a_legacy_message(self):
        self.seed(b"x" * (inbox.MAX_READ_BYTES + 1))
        self.assertEqual(self.box.read(RECIPIENT)[0], [])
        position_path = self.box.pos_path(RECIPIENT)
        self.assertTrue(position_path.exists())
        self.assertGreater(int(position_path.read_text()), 0)
        with self.path.open("ab") as stream:
            stream.write(STAMP + b" sender -> continuation\n")
        self.send("Next message")
        self.assertEqual(self.texts(self.box.read(RECIPIENT)[0]), ["Next message"])

    def test_a_maximum_unicode_message_round_trips(self):
        message = "\U0001f331" * inbox.MAX_MESSAGE
        record = self.send(message)
        self.assertEqual(self.box.read(RECIPIENT), ([record], 0))

    def cli(self, *args, root=None):
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(inbox, "default_root", return_value=root or self.root), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = inbox.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def token(self):
        code, stdout, stderr = self.cli("read", RECIPIENT)
        self.assertEqual(code, 0, stderr)
        tokens = [line.partition(": ")[2] for line in stderr.splitlines()
                  if line.startswith("position-token: ")]
        self.assertEqual(len(tokens), 1, stderr)
        return stdout, tokens[0]

    def test_confirm_consumes_only_the_printed_batch_and_is_idempotent(self):
        first = self.send("First message")
        with mock.patch.object(inbox, "MAX_READ", 1):
            self.send("Second message")
            output, token = self.token()
        self.assertIn(f'{first["at"]} sender -> First message\n', output)
        self.assertNotIn("Second message", output)
        self.assertNotIn("position-token:", output)
        self.assertFalse(self.box.pos_path(RECIPIENT).exists())
        self.send("Message appended after reading")
        self.assertEqual(self.cli("confirm", token)[0], 0)
        position = self.box.pos_path(RECIPIENT).read_bytes()
        self.assertEqual(self.cli("confirm", token)[0], 0)
        self.assertEqual(self.box.pos_path(RECIPIENT).read_bytes(), position)
        output, _ = self.token()
        self.assertNotIn("First message", output)
        self.assertIn("Second message", output)
        self.assertIn("Message appended after reading", output)

    def test_malformed_or_modified_tokens_never_consume(self):
        self.send("First message")
        _, token = self.token()
        other_last = "0" if token[-1] != "0" else "1"
        for invalid in ("invalid token", token[:-1] + other_last, token * 20):
            with self.subTest(length=len(invalid)):
                self.assertNotEqual(self.cli("confirm", invalid)[0], 0)
        self.assertFalse(self.box.pos_path(RECIPIENT).exists())

    def test_token_is_rejected_under_another_root_with_the_same_inbox_bytes(self):
        self.send("File under the original root")
        _, token = self.token()
        other = self.root.with_name("other")
        other_box = inbox.Inbox(other)
        other_box.dir.mkdir(parents=True)
        os.link(self.path, other_box.path(RECIPIENT))
        seed = self.box.dir / inbox._RECEIPT_KEY
        os.link(seed, other_box.dir / seed.name)
        self.assertNotEqual(self.cli("confirm", token, root=other)[0], 0)
        self.assertFalse(other_box.pos_path(RECIPIENT).exists())

    def test_token_is_rejected_when_the_inbox_is_replaced_with_identical_bytes(self):
        self.send("Old file")
        _, token = self.token()
        other = self.path.with_suffix(".copy")
        other.write_bytes(self.path.read_bytes())
        other.replace(self.path)
        self.assertNotEqual(self.cli("confirm", token)[0], 0)
        self.assertFalse(self.box.pos_path(RECIPIENT).exists())

    def test_token_is_rejected_for_changed_bytes_on_the_same_inode(self):
        self.send("First")
        _, token = self.token()
        self.seed(self.path.read_bytes().replace(b"First", b"Other"))
        self.assertNotEqual(self.cli("confirm", token)[0], 0)
        self.assertFalse(self.box.pos_path(RECIPIENT).exists())

    def test_token_does_not_consume_a_new_message_with_identical_text_after_truncation(self):
        with mock.patch.object(inbox, "_now_iso", return_value=STAMP.decode("ascii")):
            record = self.send("Same maintenance update")
            _, token = self.token()
            self.seed(b"")
            self.assertEqual(self.send("Same maintenance update"), record)
        self.assertNotEqual(self.cli("confirm", token)[0], 0)
        self.assertEqual(self.box.read(RECIPIENT, consume=False), ([record], 0))

    def test_clear_read_is_immediate_and_does_not_print_a_position_token(self):
        self.send("To consume")
        code, output, stderr = self.cli("read", RECIPIENT, "--clear-read")
        self.assertEqual(code, 0, stderr)
        self.assertIn("To consume", output)
        self.assertNotIn("position-token:", stderr)
        self.assertEqual(self.cli("read", RECIPIENT), (0, "", ""))
        help_out = io.StringIO()
        with contextlib.redirect_stdout(help_out), self.assertRaises(SystemExit) as exc:
            inbox.main(["read", "--help"])
        self.assertEqual(exc.exception.code, 0)
        self.assertIn("immediately consume", help_out.getvalue())
