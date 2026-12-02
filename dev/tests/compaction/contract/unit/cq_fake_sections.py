"""Sections products for the checker unit tests: small conforming builders and broken variants."""
import json
import re
from collections import Counter
from dataclasses import dataclass, replace
from types import SimpleNamespace

import cq_checks_sections as fixtures
import cq_fake_engine as fake_engine


@dataclass(frozen=True)
class FileEntry:
    path: str
    ops: tuple
    final_state: str
    last_touch_turn: int


@dataclass(frozen=True)
class ToolCallEntry:
    tool: str
    args_brief: str
    status: str
    spill_path: str = None


def file_index(messages) -> list:
    """Canned answer for the REQ-008 fixture: last touch = position of the path's last operation."""
    last = {}
    for i, (_, args) in enumerate(fixtures.FILE_OPS):
        last[args.get("path") or args["command"].split()[-1]] = i
    return [FileEntry(p, tuple(sorted(ops)), state, last[p]) for p, (ops, state) in fixtures.EXPECTED_FILES.items()]


def file_index_missing_delete(messages) -> list:
    return [replace(e, ops=("read",), final_state="exists") if e.path == "src/a5.py" else e
            for e in file_index(messages)]


def tool_journal(messages, brief=120) -> tuple:
    results = {m["tool_call_id"]: str(m["content"]) for m in messages if m.get("role") == "tool"}
    entries = []
    for m in messages:
        for c in m.get("tool_calls") or []:
            content = results.get(c["id"], "")
            spilled = re.search(r"\[full output: ([^\]]+)\]", content)
            failed = content.startswith("{") and bool(json.loads(content).get("error"))
            entries.append(ToolCallEntry(c["function"]["name"], c["function"]["arguments"][:brief],
                                         "error" if failed else "ok", spilled.group(1) if spilled else None))
    return entries[-20:], dict(Counter(e.tool for e in entries[:-20]))


def tool_journal_untrimmed(messages) -> tuple:
    return tool_journal(messages, brief=None)


def user_messages(messages, session_id, budget=40000, synthetic=fake_engine.SYNTHETIC) -> str:
    users = [str(m["content"]) for m in messages if m.get("role") == "user"
             and not str(m["content"]).startswith(synthetic)]
    whole, used = [], 0
    for text in reversed(users):
        if used + len(text) > budget:
            break
        whole.insert(0, text)
        used += len(text)
    older = users[:len(users) - len(whole)]
    quotes = ["> %s… (full text: session_search(session_id=%r))" % (t[:80], session_id) for t in older]
    return "\n\n".join(quotes + whole)


def user_messages_unbounded(messages, session_id) -> str:
    return user_messages(messages, session_id, budget=10 ** 9)


def user_messages_unfiltered(messages, session_id) -> str:
    return user_messages(messages, session_id, synthetic=())


def product(**overrides):
    sections = dict(build_file_index=file_index, build_tool_journal=tool_journal, render_user_messages=user_messages)
    sections.update(overrides)
    return SimpleNamespace(sections=SimpleNamespace(**sections), engine=fake_engine.product().engine)
