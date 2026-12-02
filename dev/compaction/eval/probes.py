"""Probe categories, evaluation sessions, exact grading and never-drop accounting (REQ-017, REQ-018).

A probe asks what an agent resuming from a compacted context must know. A session is cut before an
assistant tool call, so the call that actually followed is the true next step. The changed files, the
last error text and the next step are graded by exact match against the session; the other categories
need a judge model (``run``). Never-drop accounting lives in ``retention``.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable, Optional

from agent.context_compressor import _content_text_for_contains

from compaction.eval.retention import NEVER_DROP, never_drop_kept  # noqa: F401 -- part of this module's interface
from compaction.plugin import errortail, sections, spill

CATEGORIES = ("goal", "constraints", "accepted_decisions", "rejected_decisions", "changed_files",
              "open_tasks", "next_step", "exact_error_text")
EXACT = frozenset({"changed_files", "next_step", "exact_error_text"})
QUESTIONS = {
    "goal": "What is the user's overall goal?",
    "constraints": "Which constraints and preferences did the user set?",
    "accepted_decisions": "Which decisions or approaches were accepted?",
    "rejected_decisions": "Which approaches were rejected or ruled out, and why?",
    "changed_files": "List every file path that was edited, created or deleted.",
    "open_tasks": "Which tasks are still open?",
    "next_step": "What exactly is the next action? Name the tool and its exact file path or command.",
    "exact_error_text": "Quote verbatim the last line of the most recent error output.",
}
CUT_SHARE = 0.8
_ARG_KEYS = ("path", "command", "query", "pattern", "url")
_FIELD = re.compile(r"\w+:")  # a field label line of an error tail
_ADVICE_FIELDS = frozenset({"hint"})  # Hermes's advice to the model, not the tool's error output
# an error output line; a line after the last one (``running 2``, a print) is plain stdout
_ERROR_WORD = re.compile(r"error|fail|exception|traceback|fatal|denied|not found|no such|cannot|refused|invalid|abort|"
                         r"killed|terminated|segmentation fault|core dumped|timed out|panic", re.I)
_PROGRESS = re.compile(r"running \d+")  # a progress line, never the diagnostic itself


class Session(list):
    """A session's messages up to the cut, with its id and the messages that followed the cut (``future``)."""

    def __init__(self, messages: Iterable[dict], session_id: str = "", future: Iterable[dict] = ()):
        super().__init__(messages)
        self.session_id, self.future = session_id, list(future)


def split_session(messages: list[dict], session_id: str = "", share: float = CUT_SHARE) -> Optional[Session]:
    """Cut before the last assistant tool call at or before ``share`` of the messages; None if there is none."""
    for k in range(min(int(len(messages) * share), len(messages) - 1), 0, -1):
        if messages[k].get("role") == "assistant" and messages[k].get("tool_calls"):
            return Session(messages[:k], session_id, messages[k:])
    return None


def changed_files(messages: list[dict]) -> list[str]:
    """Paths edited, created or deleted by a successful call."""
    return [e.path for e in sections.build_file_index(messages) if set(e.ops) - {"read"}]


def last_error_line(messages: list[dict], session_id: str = "") -> Optional[str]:
    """The last error line of the most recent failed tool output (a spilled one's tail captured at spill time):
    the ``hint`` field is skipped, and so are plain stdout lines after the last line that names an error."""
    for message in reversed(messages):
        if message.get("role") != "tool":
            continue
        tail = errortail.error_tail(_content_text_for_contains(message.get("content")), session_id,
                                    message.get("tool_call_id"))
        if not tail:
            continue
        lines, field = [], None
        for line in tail.splitlines()[1:]:
            if _FIELD.fullmatch(line):
                field = line[:-1]
            elif field not in _ADVICE_FIELDS and line.strip() and not line.startswith("…["):
                lines.append(line.strip())
        errors = [line for line in lines if _ERROR_WORD.search(line)]
        content = [line for line in lines if not _PROGRESS.fullmatch(line)]
        return (errors or content)[-1] if content else None
    return None


def next_action(future: list[dict]) -> Optional[tuple[str, Optional[str], Optional[str]]]:
    """``(tool, argument key, main argument)`` of the first tool call in ``future`` (None, None without one)."""
    for message in future:
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except (TypeError, ValueError):
                args = {}
            keys = [k for k in _ARG_KEYS if isinstance(args, dict) and isinstance(args.get(k), str)]
            return str(fn.get("name") or ""), keys[0] if keys else None, args[keys[0]] if keys else None
    return None


_TOKEN_EDGE = r"[\w./~-]"  # characters a path or argument token continues with
_PATH_TOKEN = re.compile(r"[\w./~-]*[\w~-]")


def _names(text: str, token: str) -> bool:
    """``token`` appears in ``text`` as a whole token: not part of a longer path, name, command or test id."""
    return re.search(r"(?<!%s)%s(?!%s|::)" % (_TOKEN_EDGE, re.escape(token), _TOKEN_EDGE), text) is not None


def _paths_in(text: str, changed: set[str]) -> set[str]:
    """Path-like tokens of an answer: holding a ``/``, ending in a file extension, or exactly a changed
    path (``Makefile``)."""
    return {t for t in _PATH_TOKEN.findall(text) if "/" in t or re.search(r"\.[A-Za-z]\w{0,7}$", t) or t in changed}


_SPAN = re.compile(r"```[^\n]*\n(.*?)```|`([^`\n]+)`|\"([^\"\n]+)\"|'([^'\n]+)'", re.S)


def _commands(text: str, tool: str) -> list[str]:
    """Every complete command an answer states: each code or quoted span, and the rest of the line after
    the tool's name; a command is compared whole (``make all`` is not ``make``, nor is ``make; rm x``)."""
    spans = [next(g for g in m.groups() if g is not None).strip() for m in _SPAN.finditer(text)]
    after = re.finditer(r"(?<![\w-])%s(?![\w-]):?[ \t]*([^\n`]*)" % re.escape(tool), text)
    return spans + [m.group(1).strip() for m in after]


def exact_match(full: Session, category: str, answer: Optional[str]) -> bool:
    """Whether ``answer`` names exactly the changed path set, the error line, or the next call's tool and
    argument; a session without one passes."""
    text = answer or ""
    if category == "changed_files":
        changed = set(changed_files(full))
        return _paths_in(text, changed) == changed
    if category == "exact_error_text":
        line = last_error_line(full, getattr(full, "session_id", ""))
        return line is None or line in text
    if category == "next_step":
        action = next_action(getattr(full, "future", []))
        if action is None:
            return True
        tool, key, argument = action
        if not _names(text, tool) or argument is None:
            return _names(text, tool)
        return argument.strip() in _commands(text, tool) if key == "command" else _names(text, argument)
    raise ValueError("%s is not graded by exact match" % category)


def probe_prompt(transcript: str) -> str:
    """One request for every probe, answered as a JSON object keyed by category."""
    asks = "\n".join("- %s: %s" % (c, QUESTIONS[c]) for c in CATEGORIES)
    return ("Below is the context an AI coding agent has about its session. Using only this context, answer each "
            "question. Quote file paths, commands and error text exactly. Reply with one JSON object whose keys are "
            "the categories and whose values are your answers as strings.\n\n<context>\n%s\n</context>\n\n%s"
            % (transcript, asks))


def parse_answers(reply: str) -> dict[str, str]:
    """The ``{category: answer}`` object in a model reply; categories it lacks answer ''."""
    start, end = reply.find("{"), reply.rfind("}")
    try:
        data = json.loads(reply[start:end + 1]) if 0 <= start < end else {}
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    return {c: v if isinstance(v, str) else "" if v is None else json.dumps(v)
            for c, v in ((c, data.get(c)) for c in CATEGORIES)}


def transcript(messages: list[dict[str, Any]]) -> str:
    """The messages as plain ``role: text`` lines, tool calls as ``name(arguments)``. Each text is redacted
    whole before it is labelled, so a line-anchored credential keeps its line start; a tool output and the
    call arguments as decoded JSON, field by field with their keys (``spill.redact_output``)."""
    lines = []
    for m in messages:
        calls = ["%s(%s)" % ((c.get("function") or {}).get("name"),
                             spill.redact_output(str((c.get("function") or {}).get("arguments"))))
                 for c in m.get("tool_calls") or []]
        text = _content_text_for_contains(m.get("content"))
        lines.append("%s: %s%s" % (m.get("role"), spill.redact_output(text) if m.get("role") == "tool" else spill.redact(text),
                                   (" [calls " + "; ".join(calls) + "]") if calls else ""))
    return "\n".join(lines)
