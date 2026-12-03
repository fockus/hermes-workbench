"""Commit a staged inbox span only after Hermes confirms a request carrying that span.

The stage keeps the exact byte range and a digest of those bytes; the commit re-checks the
digest under the inbox lock. A file replaced, truncated or regrown between the request and
the response fails the receipt, so the cursor never moves over bytes the turn did not deliver.
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock
from uuid import uuid4

PENDING_MAX = 64


@dataclass
class _Staged:
    session_id: str
    start: int
    end: int
    digest: str
    context: str
    request_id: str = ""


class TurnDelivery:
    def __init__(self, inbox):
        self._inbox = inbox
        self._pending: dict[str, _Staged] = {}
        self._lock = Lock()

    def stage(self, turn_id: str, session_id: str, start: int, end: int, digest: str, block: str) -> str:
        # Distinguish a replay from a byte-identical block in historical user messages.
        context = block + "\nInbox delivery reference: " + uuid4().hex
        with self._lock:
            self._pending[turn_id] = _Staged(session_id, start, end, digest, context)
            while len(self._pending) > PENDING_MAX:
                self._pending.pop(next(iter(self._pending)))
        return context

    def request(self, turn_id: str, request_id: str, messages) -> None:
        if not request_id:
            return
        with self._lock:
            staged = self._pending.get(turn_id)
            if staged is None:
                return
            staged.request_id = request_id if _contains(messages, staged.context) else ""

    def received(self, turn_id: str, request_id: str) -> None:
        if not request_id:
            return
        with self._lock:
            staged = self._pending.get(turn_id)
            if staged is None or request_id != staged.request_id:
                return
            del self._pending[turn_id]
        # Commit only the exact bytes this turn delivered. If the file was replaced,
        # truncated or rewound, the receipt fails and the staging is discarded: the
        # message stays pending and the next turn redelivers it.
        self._inbox.commit_span(staged.session_id, staged.start, staged.end, staged.digest)

    def discard(self, turn_id: str) -> None:
        with self._lock:
            self._pending.pop(turn_id, None)


def _contains(messages, context: str) -> bool:
    if not isinstance(messages, (list, tuple)):
        return False
    for message in reversed(messages):
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            return context in content
        if isinstance(content, list):
            return any(isinstance(part, dict) and isinstance(part.get("text"), str)
                       and context in part["text"] for part in content)
        return False
    return False
