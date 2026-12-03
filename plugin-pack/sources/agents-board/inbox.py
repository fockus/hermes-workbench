"""The peer-to-peer inbox: ``agents/inbox/<key>.md``, one append-only record per message.

New records are ``\\x1eMB1 <sha256> <nonce> <iso-ts> <from> -> <text>\\x1f\\n``; an urgent record
carries the optional flag token `` !U`` immediately after the sender (``<from> !U -> <text>``).
The flag is only written by a writer that knows it, so records written before it existed parse
unchanged; readers accept both shapes. The initial RS abandons any previous tail; the US trailer
keeps a legacy leading newline from completing a new frame. The digest covers the nonce and
message envelope. Legacy LF-terminated lines are accepted as written; old writers did not leave
enough information to verify already-terminated lines. An unterminated legacy tail is never
completed by a new frame. Reload readers before switching writers: old readers cannot interpret
the new framing.

The inbox key is the recipient's session id. ``resolve`` maps known board ids to that key and uses
unknown ids verbatim. Readers keep a delivery byte offset in ``<key>.pos`` and, separately, the
resume offset of a bounded scan over already-rejected bytes in ``<key>.qpos`` (never a delivery
acknowledgement). A hook scan stages a byte range plus its digest; ``post_llm_call`` commits the
range only while those bytes still match, so a replaced or truncated file can never skip a message.
A turn that injects more than once extends the staged range from the exact end it already saw
(``scan_extension``), verifying the delivered prefix digest under the lock first. The standalone
CLI can emit a receipt for later confirmation instead of consuming on read.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, List, NamedTuple, Optional, Tuple

try:  # the plugin package
    from .scrub import clean
except ImportError:  # standalone: mb-inbox.sh imports this module from the plugin directory
    from scrub import clean

MAX_MESSAGE = 500          # characters of one message text kept
MAX_SENDER = 96            # characters of the sender id kept
MAX_INJECT = 5             # messages one pre_llm_call turn may deliver
MAX_READ = 50              # messages one explicit read returns
MAX_READ_BYTES = 256 * 1024  # chunk size
MAX_SCAN_BYTES = 64 * 1024   # bytes one automatic (hook) pass may scan before it resumes later
LOCK_NAME = ".inbox.lock"
POS_SUFFIX = ".pos"
QPOS_SUFFIX = ".qpos"       # quarantine/resume offset for bytes already scanned and rejected
KEY_CHARS = 128
SAFE_PREFIX = "san-"       # reserved: a sanitized id starts with it, so a raw id may never
_STAMP = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
                    r"(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")
_UNSAFE = re.compile(r"[^A-Za-z0-9._@:-]")  # also maps whitespace, so a sender id stays one token
_MAGIC = b"\x1eMB1 "
_TRAILER = b"\x1f"
_URGENT_FLAG = " !U"        # optional record flag, immediately after the sender, before " -> "
_BOUNDARY = re.compile(rb"[\n\x1e]")
_NONCE_BYTES = 16
_NONCE_HEX = re.compile(rb"[0-9a-f]{%d}" % (2 * _NONCE_BYTES))
_MAX_ENVELOPE = (len(_MAGIC) + 65 + 2 * _NONCE_BYTES + 1 + 25 + 1 + MAX_SENDER
                 + len(_URGENT_FLAG) + 4 + 4 * MAX_MESSAGE + len(_TRAILER))
_RECEIPT_KEY = ".inbox-receipt-key"
_RECEIPT = re.compile(
    r"v1~([A-Za-z0-9._@:-]{1,%d})~([0-9]{1,20})~([0-9]{1,20})~"
    r"([0-9]{1,20})~([0-9]{1,20})~([0-9a-f]{64})~([0-9a-f]{64})"
    % (KEY_CHARS + len(SAFE_PREFIX) + 9)
)


class Scan(NamedTuple):
    """One read of an inbox without writing the position: records, the rest, and the byte span."""

    records: List[Dict[str, str]]
    remaining: int
    position: int   # the position the scan started at
    end: int        # the position just past the last segment this scan consumed
    skipped: int    # invalid or torn segments it stepped over


def default_root() -> Path:
    """The inbox root for a standalone run: ``$HERMES_HOME/.memory-bank/agents``."""
    home = os.environ.get("HERMES_HOME") or (Path.home() / ".hermes")
    return Path(home) / ".memory-bank" / "agents"


def safe_key(agent_id: Any) -> str:
    """A filesystem-safe inbox key: ``[A-Za-z0-9._@:-]``, no traversal, never empty.

    An id that had to change gets the reserved ``san-`` prefix plus a short digest, so two different
    ids can never share one inbox by accident (``..`` and ``../..`` must not become the same file) and
    a crafted raw id can never name the file a sanitized one uses — the tool and script boundaries
    refuse anything already starting with ``san-``.
    """
    raw = str(agent_id or "").strip()
    if not raw:
        return ""
    name = _UNSAFE.sub("-", raw)[:KEY_CHARS].strip(".-")
    if not name:
        name = "agent"  # a degenerate id ("..", "-") is still deliverable, never a path
    if name != raw:
        name = "%s%s-%s" % (SAFE_PREFIX, name, hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8])
    return name


def reserved(agent_id: Any) -> bool:
    """Is this a raw id that claims the sanitized-id namespace? The boundaries refuse it."""
    return str(agent_id or "").strip().startswith(SAFE_PREFIX)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sender(value: Any) -> str:
    """The sender id stored in the line: one token, scrubbed, or ``unknown``."""
    text = clean(value, MAX_SENDER) or "unknown"
    return _UNSAFE.sub("-", text) or "unknown"


def _parse(segment: bytes) -> Optional[Dict[str, str]]:
    if segment.startswith(b"\x1e"):
        if not (segment.startswith(_MAGIC) and segment.endswith(_TRAILER)):
            return None
        digest, _, content = segment[len(_MAGIC):-len(_TRAILER)].partition(b" ")
        nonce, _, segment = content.partition(b" ")
        if not _NONCE_HEX.fullmatch(nonce) or digest != hashlib.sha256(content).hexdigest().encode("ascii"):
            return None
    try:
        stamp, _, rest = segment.decode("utf-8").partition(" ")
        sender, sep, text = rest.partition(" -> ")
        urgent = bool(sep) and sender.endswith(_URGENT_FLAG)
        if urgent:
            sender = sender[:-len(_URGENT_FLAG)]
        if not (_STAMP.fullmatch(stamp) and 0 < len(sender) <= MAX_SENDER
                and not _UNSAFE.search(sender) and sep and 0 < len(text) <= MAX_MESSAGE
                and text.strip() and "\r" not in text):
            return None
        datetime.fromisoformat(stamp)
    except ValueError:
        return None
    return {"at": stamp, "from": sender, "text": text, "urgent": urgent}


_WINDOW = object()  # a read window ended with more file ahead; the scan may continue


def _segments(stream: BinaryIO, position: int, size: int,
              window: Optional[int] = None) -> Iterator[Tuple[int, Any]]:
    """Yield ``(offset, segment)`` pairs; ``segment`` is bytes, ``_WINDOW`` or ``None``.

    ``_WINDOW`` marks a full read window with more file ahead (the scan may continue);
    ``None`` marks a span that ended without a terminator (an abandoned or overlong
    fragment, counted as skipped). ``window`` bounds one pass: the stream never reads
    past that absolute offset, so a damaged file cannot be read to EOF under the lock.
    """
    stop = size if window is None else min(size, max(window, position))
    stream.seek(max(0, position - 1))
    # A previous scan may have discarded an overlong, unterminated tail up to its EOF.
    pending = b"" if not position or stream.read(1) == b"\n" else None
    offset = position
    while offset < stop:
        raw = stream.read(min(stop - offset, MAX_READ_BYTES))
        if not raw:
            break
        start = 0
        for boundary in _BOUNDARY.finditer(raw):
            index = boundary.start()
            if pending is not None:
                pending = pending + raw[start:index] if len(pending) + index - start <= _MAX_ENVELOPE else None
            if boundary[0] == b"\n":
                yield offset + index + 1, pending
                pending = b""
            else:
                if pending or (pending is None and offset + index > position):
                    yield offset + index, None  # RS abandons the previous fragment; it never completes it
                pending = b"\x1e"
            start = index + 1
        tail = raw[start:]
        if pending is not None:
            pending = pending + tail if len(pending) + len(tail) <= _MAX_ENVELOPE else None
        offset += len(raw)
        if offset < stop:
            yield offset, _WINDOW
    if pending is None and offset > position:
        yield offset, None


def _scan_records(stream: BinaryIO, position: int, size: int, limit: int,
                  budget: Optional[int] = None) -> Scan:
    records: List[Dict[str, str]] = []
    cap = max(limit, 0)
    end, skipped, remaining = position, 0, 0
    window = None if budget is None else position + max(int(budget), 0)
    for offset, segment in _segments(stream, position, size, window):
        if segment is _WINDOW:
            if records or not cap:
                remaining += 1  # lower bound: more bytes beyond the read window
                break
            # Hook delivery does not commit empty batches: keep streaming to find a valid message.
            end = offset
            continue
        record = _parse(segment) if segment else None
        if len(records) >= cap:
            remaining += record is not None
            continue
        end = offset
        if record is not None:
            records.append(record)
        elif segment != b"":
            skipped += 1
    return Scan(records, remaining, position, end, skipped)


def _span_digest(stream: BinaryIO, start: int, end: int) -> str:
    """Fingerprint the scanned bytes without allocating an arbitrarily large damaged span."""
    stream.seek(start)
    digest = hashlib.sha256()
    while start < end:
        chunk = stream.read(min(end - start, MAX_READ_BYTES))
        if not chunk:
            raise OSError("inbox changed while reading")
        digest.update(chunk)
        start += len(chunk)
    return digest.hexdigest()


def _tail_digest(stream: BinaryIO, position: int, width: int = 64) -> str:
    """Digest the bytes just before ``position``: cheap proof that a resume offset still points
    into the same file prefix (an append leaves them alone; a replacement does not)."""
    start = max(0, position - width)
    stream.seek(start)
    chunk = stream.read(position - start)
    if len(chunk) != position - start:
        raise OSError("inbox changed while reading")
    return hashlib.sha256(chunk).hexdigest()


def target_entry(board: Any, ident: str) -> Optional[Dict[str, Any]]:
    """The board entry an id names: its key, or its session id (a subagent's child session)."""
    if board is None or not ident:
        return None
    try:
        agents = board.read().get("agents") or {}
    except Exception:  # noqa: BLE001 - a corrupt board means "not known", never a failed send
        return None
    entry = agents.get(ident)
    if isinstance(entry, dict):
        return entry
    for candidate in agents.values():
        if isinstance(candidate, dict) and str(candidate.get("session_id") or "") == ident:
            return candidate
    return None


def resolve(board: Any, ident: Any) -> str:
    """The inbox key for an id: the entry's session id when the board knows it, else the id itself.

    Sending to a subagent's agent id and to its child session id land in the same inbox; an id the
    board does not know (an external client, a not-yet-registered session) is used verbatim.
    """
    ident = str(ident or "").strip()
    entry = target_entry(board, ident)
    if entry is None:
        return ident
    return str(entry.get("session_id") or entry.get("agent_id") or ident) or ident


def board_id(board: Any, ident: Any) -> str:
    """The readable agent id for an id (what a ``from`` field shows): the entry's key, else the id."""
    ident = str(ident or "").strip()
    entry = target_entry(board, ident)
    return str(entry.get("agent_id") or ident) if entry is not None else ident


class _BoardFile:
    """A read-only view of ``board.json`` for a standalone run (the same file ``registry.Board`` writes)."""

    def __init__(self, root: Path):
        self.root = Path(root)

    def read(self) -> Dict[str, Any]:
        try:
            data = json.loads((self.root / "board.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}


class Inbox:
    """The inbox directory of one Memory Bank (``<home>/.memory-bank/agents``)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.dir = self.root / "inbox"
        self.lock_path = self.dir / LOCK_NAME

    # -- paths ---------------------------------------------------------

    def path(self, agent_id: Any) -> Path:
        return self.dir / (safe_key(agent_id) + ".md")

    def pos_path(self, agent_id: Any) -> Path:
        return self.dir / (safe_key(agent_id) + POS_SUFFIX)

    def qpos_path(self, agent_id: Any) -> Path:
        """The resume offset after a pass over already-rejected bytes (never a delivery ack)."""
        return self.dir / (safe_key(agent_id) + QPOS_SUFFIX)

    # -- writing -------------------------------------------------------

    def append(self, agent_id: Any, sender: Any, text: Any,
               urgent: bool = False) -> Optional[Dict[str, Any]]:
        """Append one scrubbed record; return None for an empty id or message.

        ``urgent`` adds the optional `` !U`` flag after the sender. It is an in-record marker
        only: the ordinary write is still the delivery of record, and old readers ignore the
        flag's inbox semantics (they parse the record as a normal one).
        """
        key = safe_key(agent_id)
        message = clean(text, MAX_MESSAGE)
        if not key or not message:
            return None
        record = {"at": _now_iso(), "from": _sender(sender), "text": message,
                  "urgent": bool(urgent)}
        # A same-second resend after in-place truncation must not reuse an old CLI receipt.
        nonce = secrets.token_hex(_NONCE_BYTES)
        flag = _URGENT_FLAG if record["urgent"] else ""
        content = ("%s %s %s%s -> %s" % (nonce, record["at"], record["from"], flag,
                                         record["text"])).encode("utf-8")
        digest = hashlib.sha256(content).hexdigest().encode("ascii")
        payload = memoryview(_MAGIC + digest + b" " + content + _TRAILER + b"\n")
        with self._lock():
            descriptor = os.open(str(self.path(key)), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
            try:
                while payload:
                    written = os.write(descriptor, payload)
                    if not written:
                        raise OSError("inbox write made no progress")
                    payload = payload[written:]
            finally:
                os.close(descriptor)
        return record

    # -- reading -------------------------------------------------------

    def has_new(self, agent_id: Any) -> bool:
        """Cheap check: is there at least one unread byte? One ``stat`` plus the two offset reads."""
        key = safe_key(agent_id)
        if not key:
            return False
        try:
            size = self.path(key).stat().st_size
        except OSError:
            return False
        return size > 0 and max(self._position(key, size), self._quarantine(key, size)) < size

    def has_new_after(self, agent_id: Any, position: int) -> bool:
        """Mid-turn cheapest check: is there a byte past the staged end and both cursors?

        A ``stat`` of the inbox plus bounded reads of the two small offset files (``.pos`` and
        ``.qpos``); the inbox itself is never opened unless the answer is true, so a model call
        with nothing new stays stat + offset-read gated.
        """
        key = safe_key(agent_id)
        if not key:
            return False
        try:
            size = self.path(key).stat().st_size
        except OSError:
            return False
        return max(int(position), self._position(key, size), self._quarantine(key, size)) < size

    def scan(self, agent_id: Any, limit: int = MAX_INJECT,
             budget: Optional[int] = None) -> Scan:
        """Read at most ``limit`` unread records without updating the position file.

        ``budget`` bounds the bytes one pass may examine; the end of a bounded pass is kept
        as a quarantine position so the next pass resumes there instead of re-reading the
        whole damaged file under the lock.
        """
        return self._scan_span(agent_id, limit, budget=budget)[0]

    def scan_receipt(self, agent_id: Any, limit: int = MAX_INJECT,
                     budget: Optional[int] = None) -> Tuple[Scan, Optional[str]]:
        """Scan and fingerprint the exact scanned span in one lock (for turn receipts)."""
        result, _, digest = self._scan_span(agent_id, limit, budget=budget, issue_digest=True)
        return result, digest

    def scan_extension(self, agent_id: Any, position: int, receipt_start: int, prior_digest: str,
                       limit: int = MAX_INJECT,
                       budget: Optional[int] = None) -> Optional[Tuple[Scan, str]]:
        """Scan past ``position`` and fingerprint the whole accumulated span.

        ``prior_digest`` proves, under the same lock, that ``[receipt_start, position)`` is still
        exactly what the turn delivered; only then does the new digest over
        ``[receipt_start, end)`` cover delivered bytes only. Returns None when there is nothing
        new, when the delivered prefix changed, or when the resume point is already at EOF.
        """
        key = safe_key(agent_id)
        if not key or not prior_digest:
            return None
        path = self.path(key)
        try:
            if not path.stat().st_size:
                return None
        except OSError:
            return None
        try:
            with self._lock():
                try:
                    stream = path.open("rb")
                except OSError:
                    return None
                with stream:
                    stat = os.fstat(stream.fileno())
                    size = stat.st_size
                    if not 0 <= receipt_start < position <= size:
                        return None
                    if _span_digest(stream, receipt_start, position) != prior_digest:
                        return None
                    resume = max(int(position), self._position(key, size),
                                 self._quarantine(key, size, stream=stream))
                    if resume >= size:
                        return None
                    result = _scan_records(stream, resume, size, limit, budget)
                    # Never advance .qpos here: a bounded pass that rejected bytes must not move
                    # the resume point past the turn's still-uncommitted delivered prefix, or a
                    # failed receipt could make the next turn skip those messages. The first scan
                    # of a turn (no staged span yet) may quarantine; this extension may not.
                    if result.end <= position:
                        return None
                    return result, _span_digest(stream, receipt_start, result.end)
        except OSError:
            return None

    def _scan(self, agent_id: Any, limit: int, *, issue_token: bool = False,
              budget: Optional[int] = None) -> Tuple[Scan, Optional[str]]:
        result, token, _ = self._scan_span(agent_id, limit, issue_token=issue_token, budget=budget)
        return result, token

    def _scan_span(self, agent_id: Any, limit: int, *, issue_token: bool = False,
                   budget: Optional[int] = None,
                   issue_digest: bool = False) -> Tuple[Scan, Optional[str], Optional[str]]:
        key = safe_key(agent_id)
        if not key:
            return Scan([], 0, 0, 0, 0), None, None
        path = self.path(key)
        try:
            if not path.stat().st_size:
                return Scan([], 0, 0, 0, 0), None, None
        except FileNotFoundError:
            return Scan([], 0, 0, 0, 0), None, None
        with self._lock():
            try:
                stat = path.stat()
                position = max(self._position(key, stat.st_size), self._quarantine(key, stat.st_size))
                if position >= stat.st_size:
                    return Scan([], 0, position, position, 0), None, None
                stream = path.open("rb")
            except FileNotFoundError:
                return Scan([], 0, 0, 0, 0), None, None
            with stream:
                stat = os.fstat(stream.fileno())
                position = max(self._position(key, stat.st_size),
                               self._quarantine(key, stat.st_size, stream=stream))
                if position >= stat.st_size:
                    return Scan([], 0, position, position, 0), None, None
                result = _scan_records(stream, position, stat.st_size, limit, budget)
                if not result.records and result.end > position:
                    # No deliverable message in what this pass read: remember where to resume.
                    # This position is not a delivery acknowledgement and never moves ``.pos``.
                    self._set_quarantine(key, stream, result.end)
                digest = None
                if (issue_token or issue_digest) and result.end > position:
                    digest = _span_digest(stream, position, result.end)
                token = None
                if issue_token and digest is not None:
                    payload = (f"v1~{key}~{stat.st_dev}~{stat.st_ino}~{position}~{result.end}~"
                               f"{digest}")
                    token = f"{payload}~{self._sign(payload, create=True)}"
                return result, token, digest

    def _sign(self, payload: str, *, create: bool = False) -> str:
        # Keep the signing key private and persistent across standalone CLI invocations.
        path = self.dir / _RECEIPT_KEY
        try:
            with path.open("rb") as stream:
                secret = stream.read(33)
        except FileNotFoundError:
            if not create:
                raise
            secret = secrets.token_bytes(32)
            self._replace(path, secret)
        if len(secret) != 32:
            raise OSError("invalid inbox receipt key")
        root = self.root.resolve()
        stat = root.stat()
        scope = os.fsencode(root) + b"\0" + f"{stat.st_dev}:{stat.st_ino}~".encode("ascii")
        return hmac.new(secret, scope + payload.encode("ascii"), "sha256").hexdigest()

    def confirm(self, token: str) -> bool:
        """Confirm an issued CLI batch only if it still names the same inbox bytes."""
        match = _RECEIPT.fullmatch(token) if len(token) <= 400 else None
        if not match or not self.dir.is_dir():
            return False
        key, dev, ino, start, end, digest, signature = match.groups()
        start_pos, end_pos = int(start), int(end)
        try:
            with self._lock():
                if not hmac.compare_digest(signature, self._sign(token.rpartition("~")[0])):
                    return False
                path = self.path(key)
                with path.open("rb") as stream:
                    stat = os.fstat(stream.fileno())
                    if ((stat.st_dev, stat.st_ino) != (int(dev), int(ino))
                            or not 0 <= start_pos < end_pos <= stat.st_size
                            or _span_digest(stream, start_pos, end_pos) != digest
                            or not os.path.samestat(stat, path.stat())):
                        return False
                current = self._position(key, stat.st_size)
                if start_pos > current and start_pos != self._quarantine(key, stat.st_size):
                    return False  # do not jump over a cursor that was reset
                if end_pos > current:
                    self._set_position(key, end_pos)
                return True
        except OSError:
            return False

    def commit_span(self, agent_id: Any, start: int, end: int, digest: str) -> bool:
        """Advance to ``end`` only if the inbox bytes ``[start, end)`` still match ``digest``.

        This is the turn-delivery receipt (the CLI's ``confirm`` is the sibling path). A
        replaced, truncated or rewound file fails the check, so a staged turn can never
        advance the cursor over bytes it did not deliver; the message stays pending.
        """
        key = safe_key(agent_id)
        if not key or not digest:
            return False
        try:
            if not self.path(key).stat().st_size:
                return False
        except OSError:
            return False
        try:
            with self._lock():
                with self.path(key).open("rb") as stream:
                    stat = os.fstat(stream.fileno())
                    size = stat.st_size
                    if not 0 <= start < end <= size:
                        return False
                    if _span_digest(stream, start, end) != digest:
                        return False
                    current = self._position(key, size)
                    if start > current:
                        # A bounded scan may start beyond the delivery cursor because the
                        # bytes in between were previously scanned and quarantined.
                        if start != self._quarantine(key, size, stream=stream):
                            return False
                    if end <= current:
                        return True
                    self._set_position(key, end)
                    return True
        except OSError:
            return False

    def read(self, agent_id: Any, limit: int = MAX_INJECT,
             consume: bool = True) -> Tuple[List[Dict[str, str]], int]:
        """Unread messages (at most ``limit``) and how many more are pending; consumes by default.

        An explicit read (``agents_msg {read_from}``, ``mb-inbox.sh read --clear-read``) advances the
        position for what it returned. Automatic delivery instead scans before the turn and
        commits after a matching successful provider response.
        """
        key = safe_key(agent_id)
        if not key:
            return [], 0
        result = self.scan(key, limit=limit)
        if consume and result.end > result.position:
            self.commit(key, result.end)
        return result.records, result.remaining

    def commit(self, agent_id: Any, position: int) -> None:
        """Advance the stored position to ``position``: never rewinds, tolerates truncation.

        The accessor is idempotent (a second commit at the same offset writes nothing), and a
        position past the current end means the file was replaced: the stored position resets to the
        start rather than skipping the new content.
        """
        key = safe_key(agent_id)
        if not key:
            return
        try:
            self.path(key).stat().st_size
        except OSError:
            return
        with self._lock():
            try:
                size = self.path(key).stat().st_size
            except OSError:
                return
            current = self._position(key, size)
            target = max(int(position), 0)
            if target > size:  # a truncated/replaced file: start over, never lose a line
                target = 0
            if target <= current:
                return  # already there, or a concurrent explicit read went further: never rewind
            self._set_position(key, target)

    def _quarantine(self, key: str, size: int, stream: Optional[BinaryIO] = None) -> int:
        """The resume offset for bytes an earlier pass scanned and rejected, or 0 when stale.

        It is deliberately separate from ``.pos``: a delivery acknowledgement and a bounded
        scan's restart point must never be confused. The stored tail digest proves the offset
        still points into the same file prefix (an append leaves it valid; a replacement or a
        truncation invalidates it, so new bytes are never skipped).
        """
        try:
            data = json.loads((self.dir / (key + QPOS_SUFFIX)).read_text("utf-8"))
        except (OSError, ValueError):
            return 0
        try:
            position, dev, ino = int(data["pos"]), int(data["dev"]), int(data["ino"])
            tail, mtime_ns = str(data["tail"]), int(data["mtime_ns"])
        except (KeyError, TypeError, ValueError):
            return 0
        if not 0 < position <= size:
            return 0
        try:
            if stream is not None:
                stat = os.fstat(stream.fileno())
                if (stat.st_dev, stat.st_ino) != (dev, ino):
                    return 0
                if _tail_digest(stream, position) != tail:
                    return 0
            else:
                stat = self.path(key).stat()
                if (stat.st_dev, stat.st_ino) != (dev, ino):
                    return 0
                # Cheap path: a same-size rewrite must carry a different mtime; a larger file
                # forces a scan, where the tail digest is verified before the offset is used.
                if size == position and stat.st_mtime_ns != mtime_ns:
                    return 0
        except OSError:
            return 0
        return position

    def _set_quarantine(self, key: str, stream: BinaryIO, position: int) -> None:
        stat = os.fstat(stream.fileno())
        data = {"pos": int(position), "dev": stat.st_dev, "ino": stat.st_ino,
                "mtime_ns": stat.st_mtime_ns, "tail": _tail_digest(stream, position)}
        self._replace(self.dir / (key + QPOS_SUFFIX),
                      json.dumps(data, separators=(",", ":")).encode("ascii"))

    def _position(self, key: str, size: int) -> int:
        """The stored byte offset, clamped to a valid start: a missing, junk or stale one is 0."""
        try:
            value = int((self.dir / (key + POS_SUFFIX)).read_text("utf-8").strip() or "0")
        except (OSError, ValueError):
            return 0
        return value if 0 <= value <= size else 0

    def _set_position(self, key: str, position: int) -> None:
        self._replace(self.dir / (key + POS_SUFFIX), str(position).encode("ascii"))

    def _replace(self, target: Path, content: bytes) -> None:
        handle, tmp = tempfile.mkstemp(dir=str(self.dir), prefix=".%s." % target.name, suffix=".tmp")
        try:
            with os.fdopen(handle, "wb") as stream:
                stream.write(content)
            os.replace(tmp, target)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp)
            raise

    @contextmanager
    def _lock(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        with open(self.lock_path, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)


# -- the standalone CLI behind mb-inbox.sh -------------------------------------------------------

# ``send`` options; a leading-dash text must be moved behind ``--`` without swallowing them.
_SEND_FLAGS = ("--urgent",)


def _protect_text(argv: List[str]) -> List[str]:
    """Let ``send <id> -alert [--urgent]`` send: a text that starts with ``-`` goes after ``--``.

    ``send`` options are lifted in front of the separator first, so ``send id -text --urgent`` and
    ``send id --urgent -text`` both parse to the same (agent id, text, urgent) instead of leaving
    the flag behind ``--`` as a third positional.
    """
    if not (len(argv) >= 3 and argv[0] == "send"):
        return argv
    flags = [arg for arg in argv[2:] if arg in _SEND_FLAGS]
    rest = [arg for arg in argv[2:] if arg not in _SEND_FLAGS]
    if not rest or not rest[0].startswith("-") or rest[0] == "--":
        return argv  # nothing to protect (or the caller wrote its own separator)
    return argv[:2] + flags + ["--"] + rest


def _environment_notifier():
    """A Notifier from ``$HERMES_HOME/config.yaml`` (the gateway's own plugin settings).

    The CLI has no plugin context, so it reads the same ``settings.notify`` subtree and exports
    the bot token from ``$HERMES_HOME/.env`` into this process only (never printed).
    """
    try:  # the plugin package
        from . import notify
    except ImportError:  # standalone: python3 inbox.py from the plugin directory
        import notify
    home = Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))
    config = notify.NotifyConfig.from_home(home)
    notify.export_env_token(home)
    return notify.Notifier(config)


def main(argv: Optional[List[str]] = None, board: Any = None, notifier: Any = None) -> int:
    """Send, read, and confirm messages over ``$HERMES_HOME``.

    Send and read resolve an id through ``board.json`` like ``agents_msg``: a hit uses the
    entry's ``session_id`` (the inbox key), a miss uses the id verbatim. ``board`` is a
    ``registry.Board`` when mb-inbox.sh loaded the package; a standalone ``python3 inbox.py`` run
    falls back to a read-only view of the same file. ``notifier`` is the urgent-copy path; without
    one, ``--urgent`` builds a Notifier from the gateway config (and is an honest no-op when
    notify is disabled).
    """
    parser = argparse.ArgumentParser(
        prog="mb-inbox.sh",
        description="Peer messages for agents: one append-only inbox file per agent session.")
    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser("send", help="append one message to an agent's inbox")
    send.add_argument("agent_id")
    send.add_argument("text")
    send.add_argument("--urgent", action="store_true",
                      help="also send the owner a notify copy of this message (needs notify enabled)")
    read = commands.add_parser(
        "read", help="print unread messages",
        description="Print unread messages; the position token on stderr is for later confirmation.")
    read.add_argument("agent_id")
    read.add_argument("--clear-read", action="store_true",
                      help="immediately consume the printed batch instead of emitting a position token")
    confirm = commands.add_parser("confirm", help="consume the batch named by a read's position token")
    confirm.add_argument("token")
    args = parser.parse_args(_protect_text(list(argv if argv is not None else sys.argv[1:])))
    root = Path(getattr(board, "root", None) or default_root())
    box = Inbox(root)
    if args.command == "confirm":
        if box.confirm(args.token):
            return 0
        print("mb-inbox: invalid or obsolete position token", file=sys.stderr)
        return 2
    if board is None:
        board = _BoardFile(root)
    if reserved(args.agent_id):
        print("mb-inbox: agent id %r uses the reserved prefix %r (ids that needed sanitizing own it)"
              % (args.agent_id, SAFE_PREFIX), file=sys.stderr)
        return 2
    key = resolve(board, args.agent_id)
    if args.command == "send":
        try:
            record = box.append(key, "external", args.text, urgent=args.urgent)
        except (OSError, UnicodeError):
            print("mb-inbox: message could not be stored", file=sys.stderr)
            return 1
        if record is None:
            print("mb-inbox: agent id and non-empty text are required", file=sys.stderr)
            return 2
        if args.urgent:
            try:
                if notifier is None:
                    notifier = _environment_notifier()
                status = notifier.urgent(sender=record["from"], recipient=args.agent_id,
                                         text=record["text"])
            except Exception:  # noqa: BLE001 - the message is stored; the copy is best-effort
                status = "error"
            if status == "notify_disabled":
                print("mb-inbox: urgent copy skipped: notify_disabled", file=sys.stderr)
            elif status == "rate_limited":
                print("mb-inbox: urgent copy skipped: urgent_rate_limited", file=sys.stderr)
            elif status == "queued":
                notifier.flush()  # a short CLI process must not let the daemon thread die unsent
            else:
                print("mb-inbox: urgent copy failed", file=sys.stderr)
        print("%s -> %s" % (record["at"], record["from"]))
        return 0
    try:
        result, token = box._scan(key, limit=MAX_READ, issue_token=True)
    except OSError:
        print("mb-inbox: inbox could not be read", file=sys.stderr)
        return 1
    for record in result.records:
        print("%s %s%s -> %s" % (record["at"], record["from"],
                                 " [urgent]" if record.get("urgent") else "", record["text"]))
    if result.skipped:
        print("mb-inbox: skipped %d torn segments" % result.skipped, file=sys.stderr)
    if result.remaining:
        print("mb-inbox: %d more message(s) not shown" % result.remaining)
    if token:
        sys.stdout.flush()
        if not args.clear_read:
            print("position-token: " + token, file=sys.stderr)
        elif not box.confirm(token):
            print("mb-inbox: printed batch was not consumed", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through mb-inbox.sh
    raise SystemExit(main())
