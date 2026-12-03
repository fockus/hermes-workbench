"""The append-only stale event journal; callers hold the board's interprocess lock."""

from __future__ import annotations

import json
import os

MAX_RECORD_BYTES = 16 * 1024
MAX_EVENT_ID = 128        # the journal event is fixed-width: no stored entry field can enlarge it
MAX_EVENT_STAMP = 40
CLAIM_BATCH = 2000


def _event(entry):
    """The bounded, fixed-field journal event for one stale flip.

    Never serialize the whole entry: a foreign writer (or an older version) can leave an
    arbitrary field of any size in board.json, and one such entry must not make every later
    board write fail on the journal record limit.
    """
    return {"event": "stale",
            "agent_id": str(entry.get("agent_id") or "")[:MAX_EVENT_ID],
            "updated_at": str(entry.get("updated_at") or "")[:MAX_EVENT_STAMP]}


class StaleEvents:
    def __init__(self, root, write_position):
        self.path = root / "events.jsonl"
        self.position = root / ".events.pos"
        self._write_position = write_position

    def publish(self, flipped):
        if not flipped:
            return
        wanted = {self._identity(entry): entry for entry in flipped}
        # If a writer died after appending but before publishing board.json, the next sweep
        # sees the same transition. Its still-unclaimed event already represents that flip.
        for _, entry in self._pending():
            if entry is not None:
                wanted.pop(self._identity(entry), None)
        if not wanted:
            return
        with self.path.open("a+b") as stream:
            if stream.seek(0, os.SEEK_END):
                stream.seek(-1, os.SEEK_END)
                if stream.read(1) != b"\n":
                    stream.write(b"\n")  # bound a previous interrupted append without editing it
            for entry in wanted.values():
                event = _event(entry)
                raw = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode()
                stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())

    def claim(self):
        claimed, end = [], None
        for end, entry in self._pending():
            if entry is not None:
                claimed.append(entry)
            if len(claimed) == CLAIM_BATCH:
                break
        if end is not None:
            self._write_position(self.position, str(end))
        return claimed

    def _pending(self):
        try:
            stream = self.path.open("rb")
        except FileNotFoundError:
            return
        with stream:
            size = os.fstat(stream.fileno()).st_size
            stream.seek(self._offset(size))
            while raw := stream.readline(MAX_RECORD_BYTES + 1):
                oversized = len(raw) > MAX_RECORD_BYTES
                if oversized:
                    while raw and not raw.endswith(b"\n"):
                        raw = stream.readline(MAX_RECORD_BYTES + 1)
                if not raw.endswith(b"\n"):
                    break
                yield stream.tell(), None if oversized else self._parse(raw)

    def _offset(self, size):
        try:
            start = int(self.position.read_text("utf-8"))
        except (OSError, ValueError):
            return 0
        return start if 0 <= start <= size else 0

    @staticmethod
    def _identity(entry):
        return (str(entry.get("agent_id") or "")[:MAX_EVENT_ID],
                str(entry.get("updated_at") or "")[:MAX_EVENT_STAMP])

    @staticmethod
    def _parse(raw):
        try:
            entry = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        if (isinstance(entry, dict) and entry.get("event") == "stale"
                and isinstance(entry.get("agent_id"), str)
                and isinstance(entry.get("updated_at"), str)):
            return entry
        return None
