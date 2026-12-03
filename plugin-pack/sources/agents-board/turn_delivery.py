"""Commit a staged inbox span only after Hermes finalizes a turn that carried every staged block.

A turn may inject more than once: a message can arrive between model calls. Each injection is a
chunk that extends the turn's staged byte range and carries a fresh digest of the WHOLE accumulated
range ``[start, end)``. The digest of the previous range is re-checked under the inbox lock before
the extension is accepted, so the accumulated digest only ever covers bytes this turn delivered.
Nothing is committed before ``post_llm_call``: a crash, a local finalization or a vetoed request
leaves the cursor untouched and the next turn redelivers every message (at-least-once, no partial
window).

A chunk counts as delivered only when a provider request containing its exact framed block got a
successful response (``pre_api_request`` sees it, ``post_api_request`` confirms that request). The
turn commits only when EVERY chunk is confirmed and the digest still matches; otherwise the staging
is discarded without moving ``.pos``. The withheld-marker guard is structural: a vetoed turn's
request carries the withheld placeholder instead of the block, so its chunk is never confirmed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from threading import Lock
from typing import List, NamedTuple, Optional
from uuid import uuid4

PENDING_MAX = 64


@dataclass
class _Chunk:
    start: int              # the accumulated receipt start (the first injection's scan position)
    end: int                # the accumulated receipt end after this injection
    digest: str             # sha256 over [start, end) as staged
    context: str            # the exact injected block plus a unique replay reference
    pending_request: str = ""
    confirmed_request: str = ""


@dataclass
class _Staged:
    session_id: str
    chunks: List[_Chunk] = field(default_factory=list)


class _Snapshot(NamedTuple):
    start: int
    end: int
    digest: str


class TurnDelivery:
    def __init__(self, inbox):
        self._inbox = inbox
        self._pending: dict[str, _Staged] = {}
        self._lock = Lock()

    def snapshot(self, turn_id: str, session_id: str) -> Optional[_Snapshot]:
        """The turn's staged range (what the next injection extends), or None."""
        with self._lock:
            staged = self._pending.get(turn_id)
            if staged is None or staged.session_id != session_id or not staged.chunks:
                return None
            last = staged.chunks[-1]
            return _Snapshot(last.start, last.end, last.digest)

    def stage(self, turn_id: str, session_id: str, start: int, end: int, digest: str, block: str) -> str:
        # Distinguish a replay from a byte-identical block in historical user messages.
        context = block + "\nInbox delivery reference: " + uuid4().hex
        with self._lock:
            self._pending[turn_id] = _Staged(session_id, [_Chunk(start, end, digest, context)])
            self._prune()
        return context

    def extend(self, turn_id: str, session_id: str, prior_end: int, prior_digest: str,
               end: int, digest: str, block: str) -> Optional[str]:
        """Append one mid-turn injection; None when the staging moved under us (never a duplicate)."""
        context = block + "\nInbox delivery reference: " + uuid4().hex
        with self._lock:
            staged = self._pending.get(turn_id)
            if staged is None or staged.session_id != session_id or not staged.chunks:
                return None
            last = staged.chunks[-1]
            if last.end != prior_end or last.digest != prior_digest or end <= prior_end:
                return None
            staged.chunks.append(_Chunk(last.start, end, digest, context))
            return context

    def request(self, turn_id: str, request_id: str, messages) -> None:
        if not request_id:
            return
        with self._lock:
            staged = self._pending.get(turn_id)
            if staged is None:
                return
            for chunk in staged.chunks:
                if not chunk.confirmed_request and _contains(messages, chunk.context):
                    chunk.pending_request = request_id

    def received(self, turn_id: str, request_id: str) -> None:
        """The request that carried a chunk got a provider response: confirm just that request."""
        if not request_id:
            return
        with self._lock:
            staged = self._pending.get(turn_id)
            if staged is None:
                return
            for chunk in staged.chunks:
                if chunk.pending_request == request_id:
                    chunk.confirmed_request = request_id

    def finish(self, turn_id: str) -> None:
        """Finalize one turn: commit the accumulated span only when every chunk was confirmed.

        A missing, vetoed or locally-finalized request leaves at least one chunk unconfirmed; the
        staging is dropped without moving the cursor, so the next turn redelivers those messages.
        """
        with self._lock:
            staged = self._pending.pop(turn_id, None)
        if staged is None or not staged.chunks:
            return
        if any(not chunk.confirmed_request for chunk in staged.chunks):
            return
        last = staged.chunks[-1]
        # Commit only the exact bytes every request of this turn delivered. If the file was
        # replaced, truncated or rewound, the receipt fails and the staging is discarded: the
        # messages stay pending and the next turn redelivers them.
        self._inbox.commit_span(staged.session_id, last.start, last.end, last.digest)

    def _prune(self) -> None:
        while len(self._pending) > PENDING_MAX:
            self._pending.pop(next(iter(self._pending)))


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
