"""What was said and written since the caller last looked: the redacted texts a memory keeper distils.

``changes(indexer, profile, marks, settled_before, limit)`` reads ``state.db`` and the Memory Bank files, never the
index (its passages overlap and are cut). ``marks`` maps a ref to the ``mark`` this function gave for it last time:

* a session with new messages gives those after its mark, with the user message before them for context; one that
  was rewound since gives all its messages. A session active after ``settled_before`` waits for the next call;
* a bank file with another content hash gives its whole text.

Sources come oldest first until their texts pass ``limit`` characters (always at least one); ``more`` says some are
left, and ``sessions`` names every session that exists (None: unknown), so the caller can forget the deleted ones. Every text passes the redactor bound to its profile, as the index does, so a caller may send it to a model.
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING, Any, Mapping

from hermes_recall import sources
from hermes_recall.chunker import is_binary
from hermes_recall.indexer_reconcile import _redact, label
from hermes_recall.indexer_secrets import owner_scope

if TYPE_CHECKING:
    from hermes_recall.indexer import Indexer


def _mark(session: sources.Session) -> str:
    return "%r:%d" % (session.updated_at, session.rewind_count)


def _seen(mark: str) -> tuple[float, int]:
    when, _, rewound = mark.partition(":")
    try:
        return float(when), int(rewound)
    except ValueError:
        return 0.0, -1  # not a mark of ours: read everything


def _new_messages(session: sources.Session, mark: str | None) -> list[tuple[str, str, float]]:
    if mark is None:
        return session.messages
    when, rewound = _seen(mark)
    if rewound != session.rewind_count:
        return session.messages
    first = next((i for i, (_, _, ts) in enumerate(session.messages) if ts > when), None)
    if first is None:
        return []
    while first > 0 and session.messages[first][0] != "user":
        first -= 1  # a reply is read with its question
    return session.messages[first:]


def changes(indexer: "Indexer", profile: str, marks: Mapping[str, str], settled_before: float,
            limit: int) -> dict[str, Any]:
    home = sources.profiles(indexer.home)[profile]
    found: list[dict[str, Any]] = []
    with owner_scope(indexer, profile):
        origins = sources.session_origins(home)
        for session in sources.sessions(home):
            if session.updated_at > settled_before or marks.get(session.id) == _mark(session):
                continue
            messages = _new_messages(session, marks.get(session.id))
            found.append({"kind": "session", "ref": session.id, "label": session.id, "project_id": session.project_id,
                          "origin": (origins or {}).get(session.id, ""), "mark": _mark(session), "updated_at": session.updated_at,
                          "messages": messages})
        for doc in sources.documents(indexer.home, profile) or []:
            if doc.kind != "memory_bank":
                continue
            try:
                raw, mtime = doc.path.read_bytes(), doc.path.stat().st_mtime
            except OSError:
                continue
            digest = hashlib.sha256(raw).hexdigest()
            if digest == marks.get(doc.ref) or mtime > settled_before or is_binary(raw):
                continue
            found.append({"kind": doc.kind, "ref": doc.ref, "label": label(doc.ref), "project_id": doc.project_id,
                          "origin": "", "mark": digest, "updated_at": mtime, "messages": [("note", raw.decode("utf-8"), mtime)]})
        found.sort(key=lambda s: (s["updated_at"], s["ref"]))
        taken, size = [], 0
        for source in found:
            length = sum(len(text) for _, text, _ in source["messages"])
            if taken and size + length > limit:
                break
            source["messages"] = [{"role": role, "text": _redact(text), "ts": ts} for role, text, ts in source["messages"]]
            taken.append(source)
            size += length
    return {"sources": taken, "more": len(taken) < len(found), "sessions": None if origins is None else sorted(origins)}
