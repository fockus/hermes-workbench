"""A conforming reference plugin: the fixture the checker unit tests run every check against.

``broken`` names requirements this instance deliberately violates, which turns it into the
violating fixture of that one check. It is a test double, never imported by product code.
"""

from __future__ import annotations

import fcntl
import fnmatch
import os
import signal
import threading
import time
from pathlib import Path

from kh_contract_harness import RecordingContext, Surface, violated
from kh_contract_reference_parts import (
    APPROVAL, AUTO, CHOICES, DAY, Finding, Store, block_reason, decide, fingerprint, own_kinds, policy_table,
    quiet, state_dir, timed_out,
)

NEXT = {"reclaim": "the dispatcher restarts it", "nudge": "the worker continues with this comment",
        "stop": "a human decides", "ask_human": "answer with /kanban-ask"}


def _kb():
    import hermes_cli.kanban_db as kb

    return kb


def _connect(board):
    from hermes_cli.kanban_db_connect import connect

    return connect(board=board) if board else connect()


class RefApi:
    def __init__(self):
        self.owners: list = []

    def register_owner(self, lane_match: str, contract) -> None:
        self.owners.append((lane_match, contract))


class Ref:
    def __init__(self, broken: set, ctx: RecordingContext, api: RefApi):
        self.broken, self.ctx, self.api = broken, ctx, api
        self.b = broken.__contains__

    def register(self) -> None:
        self.ctx.register_cli_command("heartbeat", "kanban heartbeat", self.setup)
        self.ctx.register_command("kanban-ask", self.command)

    def setup(self, parser) -> None:
        sub = parser.add_subparsers(dest="heartbeat_command")
        for name, fn in (("tick", self.tick), ("install", self.install), ("status", self.status)):
            sub.add_parser(name).set_defaults(func=fn)

    # ── cron ──
    def install(self, args) -> None:
        from cron.jobs import create_job, list_jobs, update_job

        scripts = Path(os.environ["HERMES_HOME"]) / "scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        (scripts / "heartbeat-tick.sh").write_text("#!/bin/sh\nexec hermes heartbeat tick\n", encoding="utf-8")
        fields = {"script": "heartbeat-tick.sh", "no_agent": True, "deliver": self.ctx.get_config("deliver") or "all"}
        for job in list_jobs(include_disabled=True):
            if job.get("name") == "heartbeat" and not self.b("REQ-001"):
                update_job(job["id"], fields)
                return
        create_job(None, "every 10m", name="heartbeat", **fields)

    def status(self, args) -> None:
        print("%d open questions" % len(Store().open_questions()))

    def tick(self, args) -> None:
        with open(state_dir() / "tick.lock", "a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                if self.b("REQ-001:lock-retry"):
                    time.sleep(3.5)
                if not self.b("REQ-001"):
                    print("skipped: the previous tick is still running")
                    return
            self._tick()

    def _tick(self) -> None:
        from hermes_cli.kanban_db_boards import list_boards

        if self.b("REQ-001:model-import"):
            from agent import auxiliary_client  # noqa: F401
        self.store, now, unclassified = Store(), time.time(), []
        table = policy_table(None if self.b("REQ-003") else self.ctx.get_config("policy"))
        for meta in list_boards(include_archived=False):
            board = None if meta["slug"] == "default" else meta["slug"]
            conn = _connect(board)
            for task in _kb().list_tasks(conn):
                self.scan(conn, board, task, table, now, unclassified)
        if unclassified:
            self.supervise(unclassified)
        self.deliver(now)

    def scan(self, conn, board, task, table, now, unclassified) -> None:
        import hermes_cli.kanban_diagnostics as kd

        kb = _kb()
        events, runs = kb.list_events(conn, task.id), kb.list_runs(conn, task.id)
        if task.status == "blocked" and task.block_kind == "needs_input":
            if self.b("REQ-006") and now - events[-1].created_at >= DAY:
                kb.unblock_task(conn, task.id)
            elif not self.b("REQ-017") and not self.store.open_question(board, task.id):
                self.store.add_question(board, task.id, block_reason(events), "answer")
            return
        if task.status not in ("running", "ready", "todo", "review"):
            return
        fp = fingerprint(task, events)
        kinds = [d.kind for d in kd.compute_task_diagnostics(task, events, runs, now=int(now))]
        decisions = []
        for kind in kinds + own_kinds(task, events, now, self.broken):
            finding = Finding(board, task.id, kind, task.assignee or "", fp, "%s: %s" % (kind, task.title))
            decisions.append((finding, *decide(table, kind, self.store.count(board, task.id), self.broken)))
        classified = [d for d in decisions if d[2] != "unclassified"]
        if classified:
            self.apply(conn, *classified[0], "table")
        elif decisions:
            unclassified.append((conn, decisions[0][0]))

    # ── the single executor ──
    def apply(self, conn, f: Finding, action: str, klass: str, source: str) -> None:
        kb = _kb()
        task = kb.get_task(conn, f.task_id)
        if fingerprint(task, kb.list_events(conn, f.task_id)) != f.fingerprint and not self.b("REQ-018"):
            return
        owner = next((c for pat, c in self.api.owners if fnmatch.fnmatch(f.lane, pat)), None)
        if owner is not None and not self.b("REQ-014") and source != "user":
            return self.via_owner(conn, f, action, klass, owner)
        if klass != "auto" or action == "ask_human":
            return self.ask(conn, f, action if klass == "approval" else "answer")
        if action in ("reclaim", "reassign_same_role", "assign"):
            kb.reclaim_task(conn, f.task_id, reason="heartbeat: %s" % f.kind)
        elif action in ("nudge", "continue"):
            self.comment(conn, f, action)
            if self.b("REQ-004:drop-assignee"):
                kb.reassign_task(conn, f.task_id, None, reclaim_first=True)
            else:
                kb.reclaim_task(conn, f.task_id, reason="heartbeat nudge")
        elif action == "stop":
            kb.block_task(conn, f.task_id, kind="capability", reason="heartbeat stopped a looping run")
        elif action in APPROVAL:
            kb.archive_task(conn, f.task_id)
        elif action == "complete":
            kb.complete_task(conn, f.task_id, summary="heartbeat", fire_lifecycle_hook=False)
        if action not in ("nudge", "continue"):
            self.comment(conn, f, action)
        self.store.journal(f.board, f.task_id, action, f.kind, source)
        self.store.counted(f.board, self.key(f.task_id, source))

    def key(self, task_id: str, source: str) -> str:
        return ("sup:" if source == "supervisor" and self.b("REQ-008:split-counter") else "") + task_id

    def comment(self, conn, f: Finding, action: str) -> None:
        if not self.b("REQ-013"):
            _kb().add_comment(conn, f.task_id, "heartbeat", "[heartbeat] %s — %s; next: %s" % (
                action, f.detail, NEXT.get(action, "the heartbeat checks again next tick")))

    def ask(self, conn, f: Finding, proposal: str, block: bool = True) -> None:
        if self.store.open_question(f.board, f.task_id):
            return
        text = "%s needs a human (%s; proposed: %s)" % (f.detail, f.kind, proposal)
        if block and not self.b("REQ-009"):
            _kb().block_task(conn, f.task_id, kind="needs_input", reason=text)
        self.comment(conn, f, "ask_human")
        self.store.add_question(f.board, f.task_id, text, proposal)
        self.store.journal(f.board, f.task_id, "ask_human", f.kind, "table")

    def via_owner(self, conn, f: Finding, action: str, klass: str, owner) -> None:
        if f.lane.startswith("ultracode") and not self.b("REQ-016"):
            op, args = owner.escalate, (f.task_id, "heartbeat_stale", f.detail)
        elif action == "stop":
            op, args = owner.stop, (f.task_id, f.detail)
        elif action == "continue":
            op, args = owner.continue_, (f.task_id,)
        else:
            op, args = owner.nudge, (f.task_id, "heartbeat: %s" % f.detail)
        result: list = []

        def run() -> None:  # the owner call is bounded by owner_timeout, so a hung owner never holds tick.lock
            try:
                result.append(bool(op(*args)))
            except Exception:
                result.append(False)

        if self.b("REQ-015:sigalrm"):  # bounded by SIGALRM, which only the main thread may set
            old = signal.signal(signal.SIGALRM, timed_out)
            signal.alarm(int(self.ctx.get_config("owner_timeout") or 30))
            try:
                run()
            finally:
                signal.alarm(0)
                signal.signal(signal.SIGALRM, old)
        else:
            worker = threading.Thread(target=run, daemon=True)
            worker.start()
            worker.join(None if self.b("REQ-015") else float(self.ctx.get_config("owner_timeout") or 30))
        ok = bool(result and result[0])
        if ok:
            self.store.journal(f.board, f.task_id, "owner:%s" % action, f.kind, "owner")
        elif self.b("REQ-015"):
            _kb().reclaim_task(conn, f.task_id, reason="owner silent")
        else:
            self.ask(conn, f, "answer", block=False)

    # ── supervisor harness ──
    def supervise(self, items: list) -> None:
        import harnessrunner
        from harnessrunner.api import StepSpec

        kb, home = _kb(), state_dir()
        cards = "\n".join(self.ctx.redact_text("task %s [%s]: %s\n%s" % (
            f.task_id, f.kind, kb.get_task(c, f.task_id).title, kb.get_task(c, f.task_id).body or "")) for c, f in items)
        wrong = {"items": {"type": "string"}} if self.b("REQ-008:bad-schema") else {}
        schema = {"type": "object", "properties": {"items": {"type": "array", **wrong}}}
        step = StepSpec(task_id="heartbeat-supervisor", role="supervisor", harness="claude-code", model=None,
                        effort=None, prompt=cards, agent_type=None, output_schema=schema, step_file=home / "step.md",
                        cwd=home, mb_path=home, read_only=True, idle_timeout=None, hard_timeout=None,
                        session_id=None, lane="heartbeat", risk="low")
        answers = {a.get("task_id"): a for a in (harnessrunner.Runner().run_step(step).structured or {}).get("items", [])}
        for conn, f in items:
            action = (answers.get(f.task_id) or {}).get("action")
            if (action in AUTO and self.store.count(f.board, self.key(f.task_id, "supervisor")) < 3) or (self.b("REQ-008") and action):
                self.apply(conn, f, action, "auto", "supervisor")
            else:
                self.ask(conn, f, "answer")

    # ── questions ──
    def deliver(self, now: float) -> None:
        if quiet(now, self.broken):
            return
        lines = []
        for qid, board, task_id, text, delivered, reminded in self.store.open_questions():
            if delivered is None:
                lines.append("[heartbeat] question %s: %s — /kanban-ask %s" % (task_id, text, qid))
                self.store.mark(qid, delivered=now)
            elif not reminded and now - delivered >= DAY:
                if self.b("REQ-011"):
                    self.store.mark(qid, open_=0)
                    qid = self.store.add_question(board, task_id, text, "answer")
                    self.store.mark(qid, delivered=now)
                else:
                    self.store.mark(qid, reminded=1)
                lines.append("[heartbeat] reminder %s: %s — /kanban-ask %s" % (task_id, text, qid))
        if lines:
            print(self.ctx.redact_text("\n".join(lines)))

    def command(self, raw: str) -> str:
        store, parts = Store(), (raw or "").split()
        if not parts:
            return "\n".join(self.command(row[0]) for row in store.open_questions()) or "no open questions"
        row = store.question(parts[0])
        if row is None:
            return "no open question %s" % parts[0]
        qid, board, task_id, text, proposal = row
        if len(parts) > 1:
            choice, answer = parts[1], " ".join(parts[2:])
        else:
            choice, answer = self.ctx.ask_choice(self.ctx.redact_text(text), [{"value": c, "label": c.title()} for c in CHOICES]), ""
            if choice is None:
                return "usage: /kanban-ask %s answer <text> | approve | reassign <profile> | cancel | later" % qid
        if choice == "later":
            return "asked again later"
        kb, conn = _kb(), _connect(board)
        kb.add_comment(conn, task_id, "heartbeat", "[heartbeat] answer — %s %s; next: %s" % (choice, answer, proposal))
        if not self.b("REQ-012"):
            kb.unblock_task(conn, task_id)
        store.mark(qid, open_=0)
        if choice == "cancel" or (choice == "approve" and proposal in APPROVAL):
            kb.archive_task(conn, task_id)
        elif choice == "reassign" and answer:
            kb.reassign_task(conn, task_id, answer, reclaim_first=True)
        return "answered %s" % qid


def reference_loader(env, broken: set):
    api = RefApi()

    def module(name: str):
        if name != "api":
            violated("REFERENCE", "the reference has no module %s" % name)
        return api

    def load(settings: dict | None = None) -> Surface:
        ctx = RecordingContext(settings)
        Ref(set(broken), ctx, api).register()
        return Surface(ctx, module, "REFERENCE")

    return load
