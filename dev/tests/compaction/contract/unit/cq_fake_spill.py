"""A spill product for the checker unit tests; flags switch single behaviours off (REJECT fixtures)."""
import os
import time
from pathlib import Path
from types import SimpleNamespace


def make_spill(*, write=True, preview=True, warn=True, private=True, cleans=True, survives=True):
    def transform_tool_result(*, result, session_id="", tool_call_id="", **_):
        if not isinstance(result, str) or len(result) <= 4000:
            return None
        if not write:
            return result if not preview else result[:1500]
        try:
            folder = Path(os.environ["HERMES_HOME"]) / "cache" / "recall-spill" / (session_id or "default")
            folder.mkdir(parents=True, exist_ok=True)
            for d in (folder, folder.parent):
                os.chmod(d, 0o700 if private else 0o755)
            path = folder / ("%s.txt" % (tool_call_id or "call"))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600 if private else 0o644)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(result)
            os.chmod(path, 0o600 if private else 0o644)
        except OSError:
            if not survives:
                raise
            return result[:1500] + ("\n[warning: spill write failed, output truncated]" if warn else "")
        return (result[:1500] if preview else result) + "\n[full output: %s]" % path

    def cleanup(root, *, now=None):
        if not cleans:
            return []
        now = time.time() if now is None else now
        files = sorted((f for f in Path(root).rglob("*") if f.is_file()), key=lambda f: f.stat().st_mtime)
        removed = [f for f in files if now - f.stat().st_mtime > 14 * 86400]
        kept = [f for f in files if f not in removed]
        total = sum(f.stat().st_size for f in kept)
        for f in kept:
            if total <= 2 * 1024 ** 3:
                break
            total -= f.stat().st_size
            removed.append(f)
        for f in removed:
            f.unlink()
        return removed

    spill = SimpleNamespace(transform_tool_result=transform_tool_result, cleanup=cleanup)
    plugin = SimpleNamespace(register=lambda ctx: ctx.register_hook("transform_tool_result", transform_tool_result))
    return SimpleNamespace(plugin=plugin, spill=spill)
