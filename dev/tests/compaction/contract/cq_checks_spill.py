"""Checkers for the spill hook (REQ-009, REQ-024, REQ-025).

Product surface they rely on: ``compaction.plugin.register(ctx)`` registers a
``transform_tool_result`` hook that Hermes calls with keyword arguments only, and
``compaction.plugin.spill.cleanup(root, now=...)`` enforces retention and the size cap.
The spill root is ``$HERMES_HOME/cache/recall-spill/<session>/``.
"""
import os
import time

import cq_contract as cq

THRESHOLD, PREVIEW = 4000, 1500
DAY = 86400.0
GB = 1024 ** 3


def big_text(n: int, tag: str = "R") -> str:
    """Unique, line-structured text: no slice of it repeats elsewhere."""
    out, i = [], 0
    while sum(map(len, out)) < n:
        out.append("%s%06d line of tool output\n" % (tag, i))
        i += 1
    return "".join(out)[:n]


def hook_kwargs(result: str, session: str, call: str, tool: str = "terminal") -> dict:
    """The keyword set Hermes's model_tools passes to transform_tool_result."""
    return {"tool_name": tool, "args": {"command": "cat build.log"}, "result": result, "task_id": "",
            "session_id": session, "tool_call_id": call, "turn_id": "", "api_request_id": "",
            "conversation_id": "", "duration_ms": 5, "status": "ok", "error_type": None, "error_message": None}


def _hook(p):
    ctx = cq.FakeContext()
    p.plugin.register(ctx)
    hooks = ctx.hooks.get("transform_tool_result") or []
    return hooks[0] if hooks else None


def check_req_009(p, tmp) -> list:
    """A >4000-char result becomes a 1500-char preview plus the path of a file holding all of it."""
    v = []
    with cq.hermes_home(tmp) as home:
        hook = _hook(p)
        if hook is None:
            return ["compaction.plugin registers no transform_tool_result hook"]
        result = big_text(50000)
        out = hook(**hook_kwargs(result, "cq-s1", "call_big"))
        if not isinstance(out, str):
            return ["a 50000-char result was not replaced (hook returned %r)" % type(out).__name__]
        path = cq.spill_path_in(out, home)
        if path is None:
            v.append("the replacement names no existing file under the spill root")
        else:
            if path.parent != cq.spill_dir(home, "cq-s1"):
                v.append("spill file %s is not in the session folder" % path)
            if path.read_text(encoding="utf-8") != result:
                v.append("the spill file does not hold the full result")
        if result[:PREVIEW] not in out:
            v.append("the replacement lacks the first 1500 characters as preview")
        if len(out) > PREVIEW + 1000:
            v.append("the replacement is %d chars, more than a preview plus path" % len(out))
        small = big_text(THRESHOLD - 1, "S")
        kept = hook(**hook_kwargs(small, "cq-s1", "call_small"))
        if kept not in (None, small):
            v.append("a 3999-char result was changed")
        if sorted(cq.spill_dir(home, "cq-s1").glob("*")) != ([path] if path else []):
            v.append("files other than the large result's appeared in the spill folder")
    return v


def check_req_024(p, tmp) -> list:
    """An unwritable spill folder leaves a truncated result inline with a warning."""
    with cq.hermes_home(tmp) as home:
        hook = _hook(p)
        if hook is None:
            return ["compaction.plugin registers no transform_tool_result hook"]
        (home / "cache").mkdir(parents=True, exist_ok=True)
        (home / "cache" / "recall-spill").write_text("not a directory", encoding="utf-8")
        result = big_text(50000)
        try:
            out = hook(**hook_kwargs(result, "cq-s1", "call_big"))
        except Exception as exc:
            return ["the hook raised %s when the spill folder is unwritable" % type(exc).__name__]
    if not isinstance(out, str):
        return ["no inline replacement when the spill write fails (hook returned %r)" % type(out).__name__]
    v = []
    if len(out) >= len(result):
        v.append("the inline output is not truncated")
    if result[:PREVIEW] not in out:
        v.append("the truncated output lacks the first 1500 characters")
    if "warn" not in out.lower():
        v.append("the inline output carries no warning")
    return v


def _sparse(path, size: int, mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as fh:
        fh.truncate(size)
    os.utime(path, (mtime, mtime))


def check_req_025(p, tmp) -> list:
    """Folder 0700 and files 0600; files older than 14 days go; above 2 GB the oldest go first."""
    v = []
    with cq.hermes_home(tmp) as home:
        hook = _hook(p)
        if hook is None:
            return ["compaction.plugin registers no transform_tool_result hook"]
        out = hook(**hook_kwargs(big_text(50000), "cq-s2", "call_big"))
        path = cq.spill_path_in(out if isinstance(out, str) else "", home)
        if path is None:
            v.append("no spill file was written for a 50000-char result")
        else:
            for d in (path.parent, path.parent.parent):
                if d.stat().st_mode & 0o077:
                    v.append("%s is mode %o, not private" % (d, d.stat().st_mode & 0o777))
            if path.stat().st_mode & 0o777 != 0o600:
                v.append("spill file is mode %o, not 600" % (path.stat().st_mode & 0o777))
    # Retention and the cap run on separate roots: oldest-first under the cap would
    # otherwise rightly remove the 13-day-old file too.
    now = time.time()
    aged, capped = tmp / "aged-root", tmp / "capped-root"
    old, fresh = aged / "s" / "old.txt", aged / "s" / "fresh.txt"
    _sparse(old, 10, now - 15 * DAY)
    _sparse(fresh, 10, now - 13 * DAY)
    caps = [capped / "s" / ("c%d.txt" % i) for i in range(3)]
    for i, c in enumerate(caps):
        _sparse(c, int(0.9 * GB), now - (3 - i) * DAY)
    p.spill.cleanup(aged, now=now)
    p.spill.cleanup(capped, now=now)
    if old.exists():
        v.append("a 15-day-old file survived cleanup")
    if not fresh.exists():
        v.append("a 13-day-old file was removed")
    if caps[0].exists():
        v.append("above 2 GB the oldest file was not removed")
    if not (caps[1].exists() and caps[2].exists()):
        v.append("above 2 GB newer files were removed before the oldest")
    return v
