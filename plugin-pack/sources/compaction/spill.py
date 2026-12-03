"""Spill folder for large outputs: the shared home (shared-mechanisms.md, compaction-quality C5).

A tool result longer than ``THRESHOLD`` characters is written whole to
``$HERMES_HOME/cache/recall-spill/<session>/<call>-<call digest>-<session digest>-<12 hex>.txt`` (digests
of the full ids), walked from the Hermes home by verified descriptors (``spillfs``). In context it is replaced by its first
``PREVIEW`` characters and the file's absolute path. Folders are 0700 and files 0600. Files older
than 14 days are removed, and above 2 GB the oldest files are removed first. If the write fails,
the context keeps the truncated output with a warning.

Public API. Other plugins use only these; code-mode writes its overflow through ``write``.
- ``write(text, *, session_id, name) -> Path``: stores ``text`` whole and returns the absolute
  path. Raises ``OSError`` or ``ValueError`` when it cannot store it. Each call also enforces
  retention and the cap.
- ``transform_tool_result(**hook_kwargs) -> str | None``: the Hermes hook. Returns the
  replacement text, or None to leave the result unchanged.
- ``cleanup(root, *, now=None) -> list[Path]``: applies retention and the cap to ``root``.
  Returns the removed files.
- ``spill_root() -> Path``: ``$HERMES_HOME/cache/recall-spill``.
- ``tail_for(path, *, session_id, call_id) -> str | None``: the failure tail stored beside a spill file at
  spill time (its newest ``TAIL_READ_CAP`` bytes; the body is published after it, so a body has its tail),
  only for a bound session and a call id whose full ids the whole file name carries, read without blocking
  and without changing a mode from this user's regular file in a 0700 folder. A failed result's preview
  ends ``status: failed``; a result without a call id gets no tail.
- ``redact_fields(value)``: every string inside decoded JSON ``value`` redacted, a dict value also as the
  pair ``key: value`` (a credential known only by its field name).
- ``redact_messages(messages)``: copies with tool outputs and call arguments redacted as decoded JSON.
- ``redact(text) -> str``: Hermes's strict redactor (``redact_derived_text``) on the whole text; raises
  ``ValueError`` when it cannot run, so callers fail closed. Everything stored or shown here is
  redacted whole first: a secret cut before redaction keeps characters from its middle.
"""
from __future__ import annotations

import contextlib
import contextvars
import hashlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path

from agent.redact import redact_derived_text
from hermes_constants import get_hermes_home

from . import spillfs

THRESHOLD = 4000
PREVIEW = 1500
RETENTION_SECONDS = 14 * 86400
CAP_BYTES = 2 * 1024 ** 3
TAIL_SUFFIX = ".tail.txt"  # beside ``<name>-<hex>.txt``: a failure's last lines, captured when it is spilled
TAIL_READ_CAP = 16_000

logger = logging.getLogger(__name__)
_UNSAFE = re.compile(r"[^A-Za-z0-9_.-]+")


def spill_root() -> Path:
    return get_hermes_home() / "cache" / "recall-spill"


def _component(raw: str | None, default: str) -> str:
    """Turn an untrusted id into one path component: no separators, no leading dots, bounded length."""
    cleaned = _UNSAFE.sub("_", raw or "").lstrip(".")[:120]
    return cleaned or default


def redact(text: str) -> str:
    try:
        return redact_derived_text(text)
    except Exception as exc:  # noqa: BLE001 -- any redactor failure must withhold the text
        raise ValueError("redaction failed: %s" % type(exc).__name__) from exc


def redact_fields(value):
    """``value`` with every string inside it redacted as decoded text (its own line starts restored); a dict
    value also with its key, so a credential known only by its field name is caught (``_keyed``)."""
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {k: _keyed(k, v) if isinstance(v, str) else "[REDACTED]" if isinstance(v, (dict, list)) and
                credential_key(k) else redact_fields(v) for k, v in value.items()}
    return [redact_fields(v) for v in value] if isinstance(value, list) else value


_PROBE = "Qz7" + "Lm2Xv9Kp4Tb8Wn3Rc6Yd1Hf5Gj0Sa8Ue4Io2Pk"  # synthetic opaque value, unmasked on its own


def credential_key(key) -> bool:
    """The redactor masks a value under this field name (``api_key``, ``x-api-key``, ``Authorization``...)."""
    return _PROBE not in redact("%s: %s" % (key, _PROBE))


def _keyed(key, value: str) -> str:
    """``value`` redacted alone (a line-start credential inside it), then as the pair ``key: value``: the
    pair's redacted value part when that pass changed it, ``[REDACTED]`` when it altered the key too."""
    value, prefix = redact(value), "%s: " % key
    pair = redact(prefix + value)
    if pair == prefix + value:
        return value
    return pair[len(prefix):] if pair.startswith(prefix) else "[REDACTED]"


def redact_output(text: str) -> str:
    """A tool output redacted whole; a JSON output first field by field as decoded text, re-encoded only
    when that changed something (a credential at the start of a line inside an encoded field)."""
    try:
        data = json.loads(text)
    except ValueError:
        return redact(text)
    clean = redact_fields(data)
    return redact(json.dumps(clean, ensure_ascii=False) if clean != data else text)


def redact_messages(messages: list) -> list:
    """Copies of ``messages`` whose tool outputs and call arguments are redacted as decoded JSON
    (``redact_output``): what the Flash summary retry, on the judge's provider, may send."""
    def call(c):
        fn = c.get("function") if isinstance(c, dict) else None
        if not isinstance(fn, dict) or not isinstance(fn.get("arguments"), str):
            return c
        return {**c, "function": {**fn, "arguments": redact_output(fn["arguments"])}}

    out = []
    for m in messages:
        m = dict(m)
        if m.get("role") == "tool" and isinstance(m.get("content"), str):
            m["content"] = redact_output(m["content"])
        if m.get("tool_calls"):
            m["tool_calls"] = [call(c) for c in m["tool_calls"]]
        out.append(m)
    return out


def write(text: str, *, session_id: str | None, name: str | None) -> Path:
    """Store ``text`` whole, redacted, in the session's spill folder (0600) and return its absolute path."""
    return _store(redact(text), session_id=session_id, name=name)


def _digest(raw: str | None) -> str:
    return hashlib.sha256((raw or "").encode("utf-8", "surrogatepass")).hexdigest()[:16]


def _owner_name(session_id: str | None, call_id: str | None) -> str:
    """The start of every artifact name a result gets: its call, then digests of the full call and session
    ids, so ids that normalise to one component or prefix one another never share a name."""
    return "%s-%s-%s-" % (_component(call_id, "out")[:60], _digest(call_id), _digest(session_id))


def _store(text: str, *, session_id: str | None, name: str | None, tail: str | None = None) -> Path:
    body = _owner_name(session_id, name) + uuid.uuid4().hex[:12] + ".txt"
    # The body is published last: a body that exists has its sidecar (one publication point).
    files = ([(body[:-4] + TAIL_SUFFIX, _newest_bytes(tail, TAIL_READ_CAP))] if tail else []) + [(body, text.encode("utf-8"))]
    size = sum(len(blob) for _, blob in files)
    if size > CAP_BYTES:  # body and tail could never fit together: refused before evicting anything
        raise ValueError("output of %d bytes is over the %d-byte spill cap" % (size, CAP_BYTES))
    root, folder = spill_root(), _component(session_id, "no-session")
    root_fd = spillfs.open_root(root, create=True)
    try:
        session_fd = spillfs.open_dir(folder, root_fd, create=True)
        try:
            spillfs.publish(session_fd, files)
        finally:
            os.close(session_fd)
        # ponytail: the cap is enforced on every write by scanning the whole folder. Switch to an
        # index file if the folder grows past ~100k files.
        spillfs.cleanup_fd(root_fd, root, time.time(), RETENTION_SECONDS, CAP_BYTES,
                           keep=frozenset((folder, n) for n, _ in files))
    finally:
        os.close(root_fd)
    return root / folder / body


def _newest_bytes(text: str, cap: int) -> bytes:
    """The last ``cap`` bytes of ``text`` in UTF-8, starting at a whole character."""
    return text.encode("utf-8")[-cap:].decode("utf-8", errors="ignore").encode("utf-8")


def cleanup(root: str | os.PathLike, *, now: float | None = None) -> list[Path]:
    """Remove spill artifacts older than 14 days, then the oldest until ``root`` holds at most 2 GB.
    A linked or foreign ``root`` (or cache folder above it) is left alone."""
    root = Path(root)
    try:
        root_fd = spillfs.open_root(root, create=False)
    except OSError:
        return []
    try:
        return spillfs.cleanup_fd(root_fd, root, time.time() if now is None else now, RETENTION_SECONDS, CAP_BYTES)
    finally:
        os.close(root_fd)


EXEMPT_TOOLS = frozenset({"read_file", "codemode"})  # codemode shapes and spills its own output
_SUPPRESSED = contextvars.ContextVar("spill_suppressed", default=False)


@contextlib.contextmanager
def suppressed():
    """Leave results alone inside this block (code-mode's nested calls: it shapes them itself)."""
    token = _SUPPRESSED.set(True)
    try:
        yield
    finally:
        _SUPPRESSED.reset(token)


def transform_tool_result(*, result=None, session_id: str | None = "", tool_call_id: str | None = "",
                          tool_name: str = "", **_hook_kwargs) -> str | None:
    """Replace a result longer than THRESHOLD with a preview and its spill path."""
    # read_file is exempt, as in stock Hermes (tools/budget_config.py): reading a spill file must not spill again.
    if _SUPPRESSED.get() or tool_name in EXEMPT_TOOLS or not isinstance(result, str) or len(result) <= THRESHOLD:
        return None
    try:
        clean = redact_output(result)
    except ValueError as exc:
        logger.warning("spill: output withheld: session=%s call=%s error=%s", session_id, tool_call_id, exc)
        return "[output withheld: %d characters; the redactor failed, so nothing was stored or shown]" % len(result)
    from . import errortail  # errortail reads spill files through this module

    head, failed = clean[:PREVIEW], errortail.says_failed(clean)
    status = "failed" if failed else "ok"
    try:
        path = _store(clean, session_id=session_id, name=tool_call_id,  # a sidecar is read only by its call id
                      tail=errortail.tail_lines(clean) if failed and tool_call_id else None)
    except (OSError, ValueError) as exc:
        logger.warning("spill write failed: session=%s call=%s error=%s", session_id, tool_call_id, exc)
        return ("%s\n[spill warning: output truncated to the first %d of %d characters; "
                "the full output could not be saved (%s); status: %s]" % (
                    head, PREVIEW, len(clean), type(exc).__name__, status))
    return "%s\n[output truncated: first %d of %d characters shown; status: %s] Full output: %s" % (
        head, PREVIEW, len(clean), status, path)


def _made_by(name: str, session_id: str, call_id: str) -> bool:
    """``name`` is a whole artifact name of this session's call's result."""
    return re.fullmatch("%s-%s-%s-[0-9a-f]{12}\\.txt" % (
        re.escape(_component(call_id, "out")[:60]), _digest(call_id), _digest(session_id)), name) is not None


def tail_for(path: str, *, session_id: str | None, call_id: str | None) -> str | None:
    if not call_id or not session_id:
        return None  # a sidecar belongs to one call of one bound session; without both nothing is read
    target, root = Path(path), spill_root()
    if target.parent != root / _component(session_id, "no-session") or not _made_by(target.name, session_id, call_id):
        return None  # a reference this session's call did not make: never read
    try:
        root_fd = spillfs.open_root(root, create=False, lookup=True)
        try:
            folder_fd = spillfs.open_dir(target.parent.name, root_fd, create=False, lookup=True)  # 0700 or refused
        finally:
            os.close(root_fd)
    except OSError:
        return None
    try:
        data = spillfs.read_regular(target.name[:-4] + TAIL_SUFFIX, folder_fd, TAIL_READ_CAP)
    finally:
        os.close(folder_fd)
    return None if data is None else data.decode("utf-8", errors="replace")
