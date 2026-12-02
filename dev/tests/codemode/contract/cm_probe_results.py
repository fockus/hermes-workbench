"""Observations for REQ-014..REQ-017 and REQ-032 (what reaches the context, spill, REPL, redaction)."""

from __future__ import annotations

import os
from pathlib import Path

from cm_contract_bench import bench, import_product, plugin, product_attr
from cm_contract_support import prerequisite

ECHO = {"i": {"type": "integer"}}
TOKEN = "ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
BIG_RESULT = (
    'r = {"first": "HEADMARK-15"}\n'
    "for i in range(2000):\n"
    '    r["k" + str(i)] = "MIDMARK-15" if i == 1000 else "v" * 1000\n'
    'r["last"] = "TAILMARK-15"\n'
    "for i in range(3000):\n"
    '    tag = "LOGHEAD-15" if i == 0 else ("LOGMID-15" if i == 1500 else ("LOGTAIL-15" if i == 2999 else ""))\n'
    '    print("log line " + str(i) + " " + tag + " " + "w" * 40)\n'
    "r\n"
)


def _spill_recorder(monkeypatch) -> tuple:
    try:
        import compaction.plugin.spill as spill
    except ImportError as exc:
        prerequisite("compaction.plugin.spill is not importable (%r)" % exc)
    written: list[str] = []
    original = spill.write

    def record(text: str, *, session_id, name):
        path = original(text, session_id=session_id, name=name)
        written.append(str(path))
        return path

    monkeypatch.setattr(spill, "write", record)
    return spill, written


def _files(paths: list[str]) -> list[dict]:
    out = []
    for p in paths:
        if os.path.isfile(p):
            out.append({"path": p, "mode": os.stat(p).st_mode & 0o777, "text": Path(p).read_text(errors="replace")})
    return out


def observe_req_014(tmp_path, monkeypatch) -> dict:
    def boom(a: dict):
        raise RuntimeError("boom-7781")

    with bench(tmp_path, monkeypatch) as b:
        b.add("cm_echo", lambda a: {"i": a.get("i")}, ECHO, required=["i"])
        b.add("cm_fail", boom, ECHO)
        ctx = plugin(b, "REQ-014")
        ok = ctx.run('print("hello-14")\n{"a": 1}', "cm-s14")
        fail = ctx.run("r = await tools.cm_echo(i=1)\nawait tools.cm_fail(i=2)\n", "cm-s14")
        return {"ok": ok, "fail": fail, "ok_expected": {"a": 1}, "ok_print": "hello-14", "fail_line": 2,
                "fail_names": ["cm_echo", "cm_fail"], "tool_error": "boom-7781"}


def observe_req_015(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        spill, written = _spill_recorder(monkeypatch)
        ctx = plugin(b, "REQ-015")
        out = ctx.run(BIG_RESULT, "cm-s15")
        return {"out": out, "result_marks": ("HEADMARK-15", "TAILMARK-15", "MIDMARK-15"),
                "log_marks": ("LOGHEAD-15", "LOGTAIL-15", "LOGMID-15"), "files": _files(out["spill_paths"]),
                "session_dir": str(spill.spill_root() / "cm-s15") + os.sep, "written_paths": written}


def observe_req_016(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        b.override("read_file", lambda a: {"content": "RAWMARK-16-%s %s" % (str(a.get("path"))[-1], "z" * 20000)})
        ctx = plugin(b, "REQ-016")
        out = ctx.run('c = 0\nfor i in range(5):\n    r = await tools.read_file(path="/cm/big" + str(i))\n'
                      "    c = c + 1\nc", "cm-s16")
        side = list(ctx.injected) + list(b.env.warnings) + [f["text"] for f in _files(out["spill_paths"])]
        return {"out": out, "expected": 5, "markers": ["RAWMARK-16-%d" % i for i in range(5)], "side_texts": side}


def observe_req_017(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        b.add("cm_echo", lambda a: {"i": a.get("i")}, ECHO, required=["i"])

        def prepare(mod):
            executor = import_product("REQ-017", "codemode.executor", fresh=False)
            product_attr("REQ-017", executor, "SUSPENSION_BUDGET")
            monkeypatch.setattr(executor, "SUSPENSION_BUDGET", 2)

        ctx = plugin(b, "REQ-017", prepare=prepare)
        first = ctx.run("cm_kept_x = 41\nimport asyncio\ndef f(a):\n    return a + 1\n1", "cm-s17")
        second = ctx.run("m = asyncio\nstr(f(cm_kept_x))", "cm-s17")
        other = ctx.run("cm_kept_x", "cm-s17-other")
        renew = [ctx.run("cm_budget_v = 1\n1", "cm-s17-renew")]
        renew += [ctx.run("await tools.cm_echo(i=1)\ncm_budget_v", "cm-s17-renew") for _ in range(6)]
        return {"first": first, "second": second, "other_session": other, "renew": renew,
                "var": "cm_kept_x", "budget_var": "cm_budget_v"}


def observe_req_032(tmp_path, monkeypatch) -> dict:
    try:
        from agent.redact import redact_sensitive_text
    except ImportError as exc:
        prerequisite("agent.redact is not importable (%r)" % exc)
    if TOKEN in redact_sensitive_text("token " + TOKEN):
        prerequisite("Hermes redaction does not mask the probe token")
    with bench(tmp_path, monkeypatch) as b:
        b.add("cm_secret_api", lambda a: {"token": TOKEN, "note": "CTXMARK-32"})
        ctx = plugin(b, "REQ-032")
        call = "r = await tools.cm_secret_api()\n"
        outs = [
            ctx.run(call + 'r', "cm-s32"),
            ctx.run(call + 'print("CTXMARK-32 " + r["token"])\n1', "cm-s32"),
            ctx.run(call + 'raise ValueError("CTXMARK-32 " + r["token"])', "cm-s32"),
            ctx.run(call + 'big = {"head": "CTXMARK-32 " + r["token"]}\nfor i in range(3000):\n'
                    '    big["k" + str(i)] = "q" * 100\nbig["tail"] = r["token"]\nbig', "cm-s32"),
        ]
        spills = [f["text"] for out in outs for f in _files(out["spill_paths"])]
        return {"token": TOKEN, "marker": "CTXMARK-32", "outs": outs, "spill_texts": spills}
