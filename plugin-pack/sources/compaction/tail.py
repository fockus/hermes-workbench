"""The verbatim tail holds the last complete turn whole (REQ-013).

Stock's lean mode stubs tail tool results older than its newest rounds, and its prune stubs duplicate reads,
so the rows of that turn are put back from the history as it came into the compaction (before any prune),
newest first, while the whole retained tail stays within the tail budget; past it stock's stubs stand.
``turn_start`` finds the turn: the last real user turn of the tail when it is complete (tool work, then a final
assistant answer), else the completed turn before it (a new request, or one still in tool work: both are kept).
"""
from __future__ import annotations

from typing import Any, Callable

from agent.model_metadata import estimate_tokens_rough


def _tokens(row: dict[str, Any]) -> int:
    return estimate_tokens_rough(str(row.get("content") or "")) + estimate_tokens_rough(str(row.get("tool_calls") or ""))


def turn_start(messages: list[dict[str, Any]], tail_start: int, last_user: Callable[[list, int], int]) -> int:
    """Index of the user row that starts the last completed turn of the tail (-1: none); ``last_user`` is
    stock's ``_find_last_user_message_idx``."""
    last = last_user(messages, tail_start)
    answered = bool(messages) and messages[-1].get("role") == "assistant" and not messages[-1].get("tool_calls")
    if last < 0 or (answered and any(m.get("role") == "tool" for m in messages[last + 1:])):
        return last
    earlier = last_user(messages[:last], tail_start)
    return earlier if earlier >= 0 else last


def keep_last_turn(before: list[dict[str, Any]], after: list[dict[str, Any]], start: int, tail_start: int,
                   budget_tokens: int) -> list[dict[str, Any]]:
    """``after`` (stock's demoted rows) with the tool rows from ``start`` on restored from ``before`` (the
    rows as they came into the compaction, matched by tool-call id), newest first, while every retained row
    of the tail from ``tail_start`` on still fits ``budget_tokens``."""
    if start < 0:
        return after
    originals = {row.get("tool_call_id"): row for row in before if row.get("role") == "tool" and row.get("tool_call_id")}
    out = list(after)
    spent = sum(_tokens(row) for row in out[max(0, tail_start):])
    for i in range(len(out) - 1, start - 1, -1):
        row = out[i]
        original = originals.get(row.get("tool_call_id")) if row.get("role") == "tool" else None
        if original is None or original.get("content") == row.get("content"):
            continue
        spent += _tokens(original) - _tokens(row)
        if spent > budget_tokens:
            break
        out[i] = original
    return out
