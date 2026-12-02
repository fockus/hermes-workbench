"""Observations for REQ-011..REQ-013, REQ-018, REQ-019 and REQ-034 (nested calls, limits, refusal stop).

REQ-034 (AGR-048): a human refusal at a nested call's approval stops the whole script; a plugin-hook
block stays an error the script can handle.
"""

from __future__ import annotations

import json
import threading
import time

from cm_contract_bench import bench, plugin, threaded
from cm_contract_support import parse_output, value

ECHO = {"i": {"type": "integer"}}
LOOP = "# codemode: seconds=1\nwhile True:\n    pass\n"
CALLS_150 = "for i in range(150):\n    await tools.cm_echo(i=i)\n1\n"


def observe_req_011(tmp_path, monkeypatch) -> dict:
    from agent.tool_executor import _MAX_TOOL_WORKERS

    with bench(tmp_path, monkeypatch) as b:
        same = str(tmp_path / "same.txt")
        b.override("read_file", lambda a: {"content": "R:%s" % a.get("path")}, delay=0.3)
        b.override("patch", lambda a: {"ok": True, "n": a.get("new_string")}, delay=0.3)
        ctx = plugin(b, "REQ-011")
        reads = ", ".join('tools.read_file(path="/cm/f%02d.txt")' % i for i in range(20))
        patches = ", ".join('tools.patch(path=%r, old_string="a", new_string="%s")' % (same, n) for n in ("p1", "p2"))
        out = ctx.run("import asyncio\nres = await asyncio.gather(%s, %s)\nres" % (reads, patches), "cm-s11")
        res = value(out)
        order_ok = (isinstance(res, list) and len(res) == 22
                    and [r.get("content") if isinstance(r, dict) else r for r in res[:20]]
                    == ["R:/cm/f%02d.txt" % i for i in range(20)]
                    and [r.get("n") if isinstance(r, dict) else r for r in res[20:]] == ["p1", "p2"])
        intervals = [(c["start"], c.get("end", c["start"])) for c in b.executed("patch")]
        return {"out": out, "peak": b.peak, "cap": _MAX_TOOL_WORKERS, "order_ok": order_ok,
                "patch_intervals": intervals}


def observe_req_012(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        b.add("cm_tf", lambda a: {"v": 1})
        b.add("cm_plain", lambda a: {"v": 2})
        b.record_pre_hooks()
        b.transform_results(lambda tool, result: json.dumps({**json.loads(result), "transformed": True})
                            if tool == "cm_tf" else None)
        ctx = plugin(b, "REQ-012")
        out = ctx.run('import asyncio\na = await tools.cm_tf()\nb, c = await asyncio.gather(tools.cm_plain(), '
                      'tools.cm_plain())\n["transformed" in a, b["v"], c["v"]]', "cm-s12")
        return {"out": out, "executed": [c["name"] for c in b.calls], "session": "cm-s12",
                "hooked": [(n, s) for n, s in b.hooked if n in ("cm_tf", "cm_plain")],
                "transformed_seen": value(out) == [True, 2, 2]}


def observe_req_013(tmp_path, monkeypatch) -> dict:
    deny = "cm-denied-by-user-1313"

    def block(tool: str, args: dict):
        if tool == "write_file" and str(args.get("path", "")).endswith("marked.txt"):
            time.sleep(2.5)
            return deny
        return None

    with bench(tmp_path, monkeypatch) as b:
        b.override("write_file", lambda a: {"ok": True})
        b.record_pre_hooks(block)
        ctx = plugin(b, "REQ-013")
        out = ctx.run('# codemode: seconds=1\nawait tools.write_file(path="/cm/marked.txt", content="x")\n"after"', "cm-s13")
        return {"out": out, "deny_text": deny, "write_executed": bool(b.executed("write_file"))}


def _gated(b, name: str) -> dict:
    gates = {"release": threading.Event()}

    def gate(a: dict) -> dict:
        gates.setdefault(a.get("name"), threading.Event()).set()
        gates["release"].wait(30)
        return {"name": a.get("name")}

    b.add(name, gate, {"name": {"type": "string"}}, required=["name"])
    return gates


def _entered(gates: dict, name: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if name in gates and gates[name].is_set():
            return True
        time.sleep(0.05)
    return False


def _concurrent(b, ctx) -> dict:
    s = "cm-s18-conc"
    held, phase2 = _gated(b, "cm_gate"), _gated(b, "cm_gate2")
    ctx.run("cm_var = 7\n1", s)
    first = threaded(lambda: ctx.run('await tools.cm_gate(name="a")\ncm_var', s))
    _entered(held, "a", 20)
    second = threaded(lambda: ctx.run('await tools.cm_gate(name="b")\n2', s))
    second_ran = _entered(held, "b", 20)
    third = threaded(lambda: ctx.run('await tools.cm_gate(name="c")\n3', s))
    overlapped = _entered(held, "c", 2)
    held["release"].set()
    for box in (first, second, third):
        box.done.wait(60)
    holder = threaded(lambda: ctx.run('await tools.cm_gate2(name="h")\n1', s))
    _entered(phase2, "h", 20)
    stateless = ctx.run("cm_var", s)
    phase2["release"].set()
    holder.done.wait(60)
    return {"first": first.value or parse_output(""), "second_ran": second_ran, "third_overlapped": overlapped,
            "stateless": stateless}


def observe_req_018(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        b.add("cm_echo", lambda a: {"i": a.get("i")}, ECHO, required=["i"])
        b.add("cm_slow", lambda a: {"i": a.get("i")}, ECHO, delay=0.8, required=["i"])
        ctx = plugin(b, "REQ-018")
        start = time.monotonic()
        timed = ctx.run(LOOP, "cm-s18a")
        lowered = {"out": timed, "elapsed": time.monotonic() - start}
        tool_wait = ctx.run('# codemode: seconds=1\na = await tools.cm_slow(i=1)\nb = await tools.cm_slow(i=2)\n'
                            'a["i"] + b["i"] - 1', "cm-s18b")
        before = len(b.executed("cm_echo"))
        pragma = ctx.run("# codemode: calls=5\nfor i in range(10):\n    await tools.cm_echo(i=i)\n1", "cm-s18c")
        pragma_calls = len(b.executed("cm_echo")) - before
        before = len(b.executed("cm_echo"))
        ctx.run(CALLS_150, "cm-s18d")
        default_calls = len(b.executed("cm_echo")) - before
        memory = ctx.run('x = "a" * (300 * 1024 * 1024)\nlen(x)', "cm-s18e")
        return {"lowered_time": lowered, "tool_wait": tool_wait, "calls_pragma": {"out": pragma, "executed": pragma_calls},
                "default_calls": default_calls, "memory": memory, "concurrent": _concurrent(b, ctx), "var": "cm_var"}


def observe_req_019(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        b.add("cm_echo", lambda a: {"i": a.get("i")}, ECHO, required=["i"])
        ctx = plugin(b, "REQ-019")
        out = ctx.run(CALLS_150, "cm-s19a")
        return {"calls": {"out": out, "executed": len(b.executed("cm_echo"))}, "loop": ctx.run(LOOP, "cm-s19b")}


def observe_req_034(tmp_path, monkeypatch) -> dict:
    """AGR-048: a human "no" at a nested call's approval stops the whole script; a hook block does not."""
    from tools.approval import _COMMAND_GATE

    refused = "rm -rf cm-build-34"
    commands = ["echo cm-one-34", refused, "echo cm-three-34"]

    def terminal(a: dict) -> dict:  # stock terminal_tool._error_json shape for a command the user refused
        if a.get("command") == refused:
            return {"output": "", "exit_code": -1, "status": "blocked",
                    "error": _COMMAND_GATE.cli_denied.format(description="recursive delete", breaker="")}
        return {"output": "ok", "exit_code": 0, "error": None}

    with bench(tmp_path, monkeypatch) as b:
        b.override("terminal", terminal)
        b.add("cm_hooked", lambda a: {"v": "ran"})
        b.record_pre_hooks(lambda tool, args: "a plugin hook blocked this call" if tool == "cm_hooked" else None)
        ctx = plugin(b, "REQ-034")
        human = ctx.run("out = []\nfor c in %r:\n    try:\n        await tools.terminal(command=c)\n"
                        "        out.append(c)\n    except BaseException:\n        out.append('caught')\nout"
                        % commands, "cm-s34")
        hooked = ctx.run('try:\n    await tools.cm_hooked()\n    r = "returned"\nexcept Exception as e:\n'
                         '    r = "after" if "hook blocked" in str(e) else str(e)\nr', "cm-s34-hook")
        return {"human": human, "hooked": hooked, "commands": commands,
                "ran": [c["args"].get("command") for c in b.executed("terminal")],
                "hooked_ran": bool(b.executed("cm_hooked"))}
