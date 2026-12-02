"""Session selection for the ``gate`` command: a source session in which a secret may hide is not used
(AGR-031). The redaction of everything sent stays as the second line.

``hits(messages)`` counts the possible secrets in a session's decoded content: user and assistant text,
list-of-parts content, tool call arguments and tool outputs, and JSON inside any of their strings, walked
with each value's key. A string counts when stock ``agent.redact`` would mask any of it, alone or as
``key: value``; when it has a credential shape (a PEM block, a common key prefix, a long token mixing upper
case, lower case and digits); and a scalar under a credential key (``password: 48213977``) counts too.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterator, Optional

from compaction.plugin import spill

PEM = re.compile(r"-----BEGIN [A-Z0-9 ]+-----")
PREFIXED = re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|sk_(?:live|test)_[A-Za-z0-9]{16,}|gh[pousr]_[A-Za-z0-9]{20,}"
                      r"|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,}"
                      r"|glpat-[A-Za-z0-9_-]{20,}|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})")
TOKEN = re.compile(r"[A-Za-z0-9_+=-]{32,}")


def _shaped(text: str) -> bool:
    if PEM.search(text) or PREFIXED.search(text):
        return True
    return any(re.search("[A-Z]", t) and re.search("[a-z]", t) and re.search("[0-9]", t) for t in TOKEN.findall(text))


def _masked(text: str) -> bool:
    try:
        return spill.redact(text) != text
    except ValueError:  # the redactor cannot run: nothing can be cleared
        return True


def _values(value: Any, key: Optional[str] = None) -> Iterator[tuple[Optional[str], Any]]:
    """``(key, scalar)`` for every scalar inside ``value``; a string holding JSON is walked too."""
    if isinstance(value, str) and value.strip()[:1] in ("{", "["):
        try:
            inner = json.loads(value)
        except ValueError:
            inner = None
        if isinstance(inner, (dict, list)):
            yield key, value
            yield from _values(inner, key)
            return
    if isinstance(value, dict):
        for k, v in value.items():
            yield from _values(v, str(k))
    elif isinstance(value, list):
        for v in value:
            yield from _values(v, key)
    elif value is not None and not isinstance(value, bool):
        yield key, value


def _hit(key: Optional[str], value: Any) -> bool:
    text = str(value)
    if key is not None and text.strip() and spill.credential_key(key):
        return True
    return _masked(text) or _shaped(text) or (key is not None and _masked("%s: %s" % (key, text)))


def hits(messages: list[dict]) -> int:
    """The number of possible secrets in the content, call arguments and outputs of ``messages``."""
    found = 0
    for m in messages:
        parts = [m.get("content")] + [(c.get("function") or {}).get("arguments")
                                      for c in m.get("tool_calls") or [] if isinstance(c, dict)]
        found += sum(_hit(key, value) for part in parts for key, value in _values(part))
    return found
