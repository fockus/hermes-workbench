"""Durable obligation ledger, independent of expiring worker attempts."""

from __future__ import annotations

import contextlib
import json
import sqlite3
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from pathlib import Path

from .obligation_evidence import Criterion

INTERVAL = 30 * 60
WAKE_EXPIRY = 20 * 60
STATES = {
    "candidate": {"checking", "cancelled", "needs_review"},
    "open": {"open", "checking", "done", "waiting_human", "cancelled", "reserved", "needs_review"},
    "checking": {"open", "candidate", "done", "waiting_human", "cancelled", "reserved", "needs_review"},
    "reserved": {"open", "done", "waiting_human", "cancelled", "needs_review"},
    "waiting_human": {"open", "done", "cancelled"},
    "needs_review": {"notice_sending", "done", "cancelled"},
    "notice_sending": {"needs_review", "notified", "notice_uncertain", "cancelled"},
    "notice_uncertain": {"done", "cancelled"},
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS obligations (
    id TEXT PRIMARY KEY, profile TEXT NOT NULL, route TEXT NOT NULL, session TEXT NOT NULL,
    actor TEXT NOT NULL, source TEXT NOT NULL, slot TEXT NOT NULL, board TEXT NOT NULL,
    task TEXT NOT NULL, board_identity TEXT NOT NULL, criteria TEXT NOT NULL, created REAL NOT NULL, due REAL NOT NULL,
    state TEXT NOT NULL, version INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
    evidence TEXT NOT NULL DEFAULT '[]', queued INTEGER NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS obligations_due ON obligations (profile, state, due);
CREATE UNIQUE INDEX IF NOT EXISTS obligations_source ON obligations (profile,route,session,actor,source,slot);
CREATE UNIQUE INDEX IF NOT EXISTS obligations_card_slot ON obligations (board,task,slot) WHERE board <> '';
"""


@dataclass(frozen=True)
class Owner:
    profile: str
    route: str
    session: str
    actor: str


@dataclass(frozen=True)
class Obligation:
    id: str
    owner: Owner
    source: str
    slot: str
    board: str
    task: str
    board_identity: str
    criteria: tuple[Criterion, ...]
    created: float
    due: float
    state: str
    version: int
    attempts: int
    evidence: tuple[str, ...]


def _digest(parts: tuple[str, ...]) -> str:
    return sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def _decode(row: sqlite3.Row) -> Obligation:
    owner = Owner(*(row[field] for field in ("profile", "route", "session", "actor")))
    try:
        criteria = tuple(Criterion(**item) for item in json.loads(row["criteria"]))
        evidence = tuple(json.loads(row["evidence"]))
    except (TypeError, ValueError) as exc:
        raise sqlite3.DatabaseError("invalid obligation data") from exc
    return Obligation(row["id"], owner, row["source"], row["slot"], row["board"], row["task"], row["board_identity"], criteria,
                      row["created"], row["due"], row["state"], row["version"], row["attempts"], evidence)


class Ledger:
    def __init__(self, path: Path):
        self.path = path
        self._ready = False

    @contextlib.contextmanager
    def _connect(self, *, timeout: float = 5):
        if not self._ready:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(self.path, timeout=timeout)) as conn, conn:
            conn.row_factory = sqlite3.Row
            if not self._ready:
                conn.executescript(_SCHEMA)
                self._ready = True
            yield conn

    def register(self, *, owner: Owner, source: str, slot: str, criteria: tuple[Criterion, ...],
                 now: float, board: str = "", task: str = "", board_identity: str = "",
                 candidate: bool = False) -> Obligation:
        if (any(not isinstance(value, str) or not value.strip() for value
                in (owner.profile, owner.route, owner.session, owner.actor, source, slot))
                or bool(board) != bool(task) or not 1 <= len(criteria) <= 8 or len(set(criteria)) != len(criteria)):
            raise ValueError("invalid obligation")
        identity = (("kanban", board, task, slot) if board else
                    ("chat", owner.profile, owner.route, owner.session, owner.actor, source, slot))
        key = _digest(identity)
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO obligations (id,profile,route,session,actor,source,slot,board,task,"
                "board_identity,criteria,created,due,state) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (key, owner.profile, owner.route, owner.session, owner.actor, source, slot, board, task,
                 board_identity, json.dumps([asdict(item) for item in criteria]), now, now + INTERVAL,
                 "candidate" if candidate else "open"),
            )
            row = conn.execute("SELECT * FROM obligations WHERE id=? OR "
                               "(profile=? AND route=? AND session=? AND actor=? AND source=? AND slot=?)",
                               (key, owner.profile, owner.route, owner.session, owner.actor, source, slot)).fetchone()
            if row is None:
                raise ValueError("obligation belongs to another owner")
            item = _decode(row)
            if item.owner != owner or (board and item.board and
                                       (item.board, item.task, item.board_identity) != (board, task, board_identity)):
                raise ValueError("obligation belongs to another owner")
            if board and not item.board:
                conn.execute("UPDATE obligations SET board=?,task=?,board_identity=?,version=version+1 WHERE id=?",
                             (board, task, board_identity, item.id))
                item = replace(item, board=board, task=task, board_identity=board_identity, version=item.version + 1)
            return item

    def registered(self, owner: Owner, source: str) -> bool:
        if not self.path.is_file():
            return False
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM obligations WHERE profile=? AND route=? AND session=? AND actor=? "
                                "AND source=? AND state <> 'candidate' LIMIT 1",
                                (owner.profile, owner.route, owner.session, owner.actor, source)).fetchone() is not None

    def mark_due(self, now: float) -> None:
        if self.path.is_file():
            with self._connect() as conn:
                conn.execute("UPDATE obligations SET queued=1 WHERE queued=0 AND due <= ? "
                             "AND state IN ('open','candidate','checking','reserved')", (now,))

    def due(self, profile: str, now: float, *, marked: bool = False) -> list[Obligation]:
        if not self.path.is_file():
            return []
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM obligations WHERE profile = ? AND due <= ? "
                                "AND state IN ('open','candidate','checking','reserved') AND queued >= ? "
                                "ORDER BY due,id LIMIT 16", (profile, now, int(marked))).fetchall()
        return [_decode(row) for row in rows]

    def notices(self, owner: Owner, now: float) -> list[Obligation]:
        if not self.path.is_file():
            return []
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM obligations WHERE profile=? AND route=? AND session=? AND actor=? "
                                "AND state='needs_review' AND due<=? ORDER BY due,id LIMIT 1",
                                (owner.profile, owner.route, owner.session, owner.actor, now)).fetchall()
        return [_decode(row) for row in rows]

    def cancel_session(self, profile: str, route: str, session: str) -> None:
        if not self.path.is_file():
            return
        with contextlib.closing(sqlite3.connect(self.path.resolve().as_uri() + '?mode=rw', uri=True)) as conn, conn:
            if conn.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='obligations'").fetchone():
                conn.execute("UPDATE obligations SET state='cancelled', version=version+1, queued=0 "
                             "WHERE profile=? AND route=? AND session=? AND state NOT IN ('done','cancelled')",
                             (profile, route, session))

    def record_progress(self, owner: Owner, now: float, *, source: str = "", started: Obligation | None = None):
        if not self.path.is_file():
            return
        with self._connect() as conn:
            if started is not None:
                refs = [(started.id, started.version)] if started.owner == owner else []
            else:
                refs = conn.execute("SELECT id,version FROM obligations WHERE profile=? AND route=? AND session=? "
                                    "AND actor=? AND source=? AND state='open' LIMIT 2",
                                    (owner.profile, owner.route, owner.session, owner.actor, source)).fetchall()
            if len(refs) == 1:
                key, version = refs[0]
                conn.execute("UPDATE obligations SET due=?,queued=0 WHERE id=? AND version=? AND state='open' AND due<?",
                             (now + INTERVAL, key, version, now + INTERVAL))

    def get(self, key: str, *, timeout: float = 5) -> Obligation | None:
        if not self.path.is_file():
            return None
        with self._connect(timeout=timeout) as conn:
            row = conn.execute("SELECT * FROM obligations WHERE id = ?", (key,)).fetchone()
        return _decode(row) if row is not None else None

    def transition(self, item: Obligation, state: str, now: float, *, increment: bool = False,
                   evidence: tuple[str, ...] = (), timeout: float = 5) -> Obligation | None:
        if state not in STATES.get(item.state, set()) or (increment and (item.state, state) != ("reserved", "open")):
            raise ValueError("invalid obligation transition")
        wait = WAKE_EXPIRY if state in {"checking", "reserved"} else 0 if state == "needs_review" else INTERVAL
        proofs = tuple(ref for ref in item.evidence if ref.startswith("approval:"))
        updated = replace(item, state=state, version=item.version + 1, attempts=item.attempts + int(increment),
                          due=now + wait, evidence=tuple(dict.fromkeys(proofs + (evidence or item.evidence))))
        with self._connect(timeout=timeout) as conn:
            changed = conn.execute("UPDATE obligations SET state=?,version=?,attempts=?,due=?,evidence=?,queued=0 "
                                   "WHERE id=? AND version=? AND state=? AND due=?",
                                   (updated.state, updated.version, updated.attempts, updated.due,
                                    json.dumps(updated.evidence), item.id, item.version, item.state, item.due)).rowcount
        return updated if changed else None
