"""Observations for REQ-027..REQ-031 and REQ-035 (bulk, eval and gate, ultracode API, child agents).

Surfaces used here (design.md § Interfaces):
* ``codemode.bulk.bulk(items, write, verify, key)``: ``key(item)`` is the item id, ``write(item, retry_key)``
  writes (raising means the response was lost), ``verify(item)`` re-reads the object and answers
  ``"applied"``, ``"not_applied"`` or ``"changed"`` (changed outside the job since the frozen version).
  Returns ``confirmed``, ``verify_failed``, ``unknown``, ``not_processed`` (items or keys) and ``journal``.
* ``codemode.eval.run_eval(tasks, runner, repeats=3)``: ``tasks`` are ``{"id", "class"}``,
  ``runner(task, mode)`` returns ``accepted, fresh_tokens, cached_tokens, cost, seconds, calls``; the report
  holds ``classes[<class>][<mode>]`` with ``accepted_rate, fresh_input_tokens, cached_input_tokens,
  cost_per_accepted, p50_seconds, p95_seconds, calls``. ``codemode.eval.rollout_gate(report)`` returns a
  bool, a dict with ``passed`` or an object with ``.passed``.
* ``codemode.api.CodeModeAPI()`` with ``available()`` and ``run_limits(session_id, seconds, tool_calls)``.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
import time
from types import SimpleNamespace

from cm_contract_bench import bench, import_product, plugin, product_attr
from cm_probe_core import _fake_deps

ECHO = {"i": {"type": "integer"}}
CALLS_150 = "for i in range(150):\n    await tools.cm_echo(i=i)\n1\n"


def _bulk(req: str):
    fn = product_attr(req, import_product(req, "codemode.bulk"), "bulk")

    def run(*args):
        got = fn(*args)
        return asyncio.run(_wait(got)) if inspect.isawaitable(got) else got

    return run


async def _wait(aw):
    return await aw


def _keys(result, key) -> dict:
    if not isinstance(result, dict):
        return result
    out = dict(result)
    for cat in ("confirmed", "verify_failed", "unknown", "not_processed"):
        if isinstance(result.get(cat), list):
            out[cat] = [key(x) if isinstance(x, dict) else x for x in result[cat]]
    return out


class Store:
    def __init__(self, items: list[dict]):
        self.rows = {it["id"]: {"version": it["version"], "label": None} for it in items}
        self.writes: dict[str, int] = {}
        self.keys: dict[str, str] = {}

    def verify(self, item: dict) -> str:
        row = self.rows[item["id"]]
        if row["version"] != item["version"]:
            return "changed"
        return "applied" if row["label"] == "triaged" else "not_applied"

    def write(self, item: dict, retry_key: str) -> None:
        self.writes[item["id"]] = self.writes.get(item["id"], 0) + 1
        self.keys[item["id"]] = retry_key
        self.rows[item["id"]]["label"] = "triaged"


def observe_req_027(tmp_path, monkeypatch) -> dict:
    bulk = _bulk("REQ-027")
    items = [{"id": "issue-%02d" % i, "version": 1} for i in range(40)]
    ids, store, extra = [it["id"] for it in items], Store(items), {"id": "issue-extra", "version": 1}

    def write(item: dict, retry_key: str) -> None:
        store.write(item, retry_key)
        if item["id"] == "issue-05":
            items.append(extra)
        if item["id"] == "issue-20":
            store.rows["issue-25"]["version"] = 2

    key = lambda it: it["id"]  # noqa: E731
    result = _keys(bulk(items, write, store.verify, key), key)
    return {"result": result, "ids": ids, "changed_id": "issue-25", "extra_id": extra["id"],
            "extra_written": extra["id"] in store.writes, "retry_keys": dict(store.keys)}


def observe_req_028(tmp_path, monkeypatch) -> dict:
    bulk = _bulk("REQ-028")
    items = [{"id": "issue-%02d" % i, "version": 1} for i in range(5)]
    store, state = Store(items), {"drop": True}

    def write(item: dict, retry_key: str) -> None:
        store.write(item, retry_key)
        if item["id"] == "issue-02" and state["drop"]:
            raise TimeoutError("the response to the write was lost")

    key = lambda it: it["id"]  # noqa: E731
    first = _keys(bulk(list(items), write, store.verify, key), key)
    state["drop"] = False
    second = _keys(bulk(list(items), write, store.verify, key), key)
    return {"first": first, "second": second, "lost_id": "issue-02", "writes": dict(store.writes)}


TASKS = [{"id": "t-short-1", "class": "short"}, {"id": "t-short-2", "class": "short"}, {"id": "t-bulk-1", "class": "bulk_read"}]
BASE = {("short", "direct"): (1000, 200, 1, 0.010), ("short", "on"): (1100, 300, 2, 0.011),
        ("bulk_read", "direct"): (9000, 1000, 20, 0.090), ("bulk_read", "on"): (3000, 500, 2, 0.030)}


def _runner(table: dict, rejected: set, seconds) -> tuple:
    runs, count = [], {}

    def runner(task: dict, mode: str) -> dict:
        rep = count[(task["id"], mode)] = count.get((task["id"], mode), -1) + 1
        runs.append((task["id"], mode))
        fresh, cached, calls, cost = table[(task["class"], mode)]
        return {"accepted": (task["id"], mode, rep) not in rejected, "fresh_tokens": fresh, "cached_tokens": cached,
                "cost": cost, "seconds": seconds(task, mode, rep), "calls": calls}

    return runner, runs


def _secs(task: dict, mode: str, rep: int) -> float:
    return {"t-short-1": 1.0, "t-short-2": 1.1, "t-bulk-1": 10.0}[task["id"]] * (1.5 if mode == "on" else 1) + rep * 0.2


def _expected(table: dict, rejected: set) -> dict:
    exp = {}
    for (cls, mode), (fresh, cached, calls, cost) in table.items():
        tasks = [t for t in TASKS if t["class"] == cls]
        runs = [(t, r) for t in tasks for r in range(3)]
        accepted = sum((t["id"], mode, r) not in rejected for t, r in runs)
        exp.setdefault(cls, {})[mode] = {
            "runs": len(runs), "accepted_rate": accepted / len(runs), "cost_per_accepted": cost * len(runs) / accepted,
            "fresh_input_tokens": fresh, "cached_input_tokens": cached, "calls": calls,
            "seconds": [_secs(t, mode, r) for t, r in runs]}
    return exp


def observe_req_029(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        ctx = plugin(b, "REQ-029")
        run_eval = product_attr("REQ-029", import_product("REQ-029", "codemode.eval", fresh=False), "run_eval")
        rejected = {("t-short-2", "on", 1)}
        runner, runs = _runner(BASE, rejected, _secs)
        report = run_eval(TASKS, runner, repeats=3)
        return {"report": report, "runs": runs, "tasks": [t["id"] for t in TASKS], "expected": _expected(BASE, rejected),
                "cli_has_eval": ctx.cli_parses("eval")}


def _verdict(gate) -> object:
    if isinstance(gate, bool):
        return gate
    if isinstance(gate, dict) and isinstance(gate.get("passed"), bool):
        return gate["passed"]
    return getattr(gate, "passed", gate)


def observe_req_030(tmp_path, monkeypatch) -> dict:
    ev = import_product("REQ-030", "codemode.eval")
    run_eval, gate = product_attr("REQ-030", ev, "run_eval"), product_attr("REQ-030", ev, "rollout_gate")

    def scaled(tokens: float, short_cost: float) -> dict:
        table = {}
        for (cls, mode), (fresh, cached, calls, cost) in BASE.items():
            d = BASE[(cls, "direct")]
            if mode == "on":
                fresh, cached = int(d[0] * tokens), int(d[1] * tokens)
                cost = d[3] * (short_cost if cls == "short" else 0.5)
            table[(cls, mode)] = (fresh, cached, calls, cost)
        return table

    def verdict(table: dict, rejected: set) -> object:
        runner, _ = _runner(table, rejected, _secs)
        return _verdict(gate(run_eval(TASKS, runner, repeats=3)))

    return {"pass": verdict(scaled(0.6, 1.05), set()), "fail_tokens": verdict(scaled(0.8, 1.0), set()),
            "fail_accept": verdict(scaled(0.6, 1.05), {("t-bulk-1", "on", 0)}),
            "fail_short_cost": verdict(scaled(0.6, 1.2), set())}


def observe_req_031(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        b.add("cm_echo", lambda a: {"i": a.get("i")}, ECHO, required=["i"])
        ctx = plugin(b, "REQ-031")
        api = product_attr("REQ-031", import_product("REQ-031", "codemode.api", fresh=False), "CodeModeAPI")()
        available = api.available()
        api.run_limits("cm-s31a", 900, 200)
        ctx.run(CALLS_150, "cm-s31a")
        raised = len(b.executed("cm_echo"))
        ctx.run(CALLS_150, "cm-s31b")
        other = len(b.executed("cm_echo")) - raised
        api.run_limits("cm-s31c", 1, 200)
        start = time.monotonic()
        fast = ctx.run("while True:\n    pass\n", "cm-s31c")
        fast_s = time.monotonic() - start
        root = _fake_deps(tmp_path / "deps-missing", None)
        monkeypatch.setitem(sys.modules, "pydantic_monty", None)

        def missing(mod):
            deps = import_product("REQ-031", "codemode.deps", fresh=False)
            monkeypatch.setattr(deps, "DEPS_ROOT", root)

        plugin(b, "REQ-031", needs_deps=False, prepare=missing)
        api2 = import_product("REQ-031", "codemode.api", fresh=False).CodeModeAPI()
        return {"available": available, "available_missing": api2.available(), "raised": raised, "other": other,
                "fast": {"out": fast, "elapsed": fast_s}}


def observe_req_035(tmp_path, monkeypatch) -> dict:
    with bench(tmp_path, monkeypatch) as b:
        ctx = plugin(b, "REQ-035", install=True)
        import model_tools
        from tools.delegate_tool_toolsets import _resolve_child_toolsets

        tool = ctx.tools.get("codemode")
        toolset = tool.toolset if tool else "codemode"
        explicit = SimpleNamespace(enabled_toolsets=["file", "web", toolset], disabled_toolsets=[])
        inherited = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=[],
                                    valid_tool_names=["read_file", "web_search", "codemode"])
        child_sets, child_defs = [], None
        for parent in (explicit, inherited):
            enabled, disabled = _resolve_child_toolsets(parent, None, "leaf")
            child_sets.append(enabled)
            names = [d["function"]["name"] for d in
                     model_tools.get_tool_definitions(enabled_toolsets=enabled, disabled_toolsets=disabled, quiet_mode=False)]
            child_defs = names if child_defs is None else [n for n in child_defs if n in names]
        common = [ts for ts in child_sets[0] if ts in child_sets[1]]
        return {"codemode_toolset": toolset, "child_toolsets": common, "child_defs": child_defs,
                "child_out": ctx.run("1 + 2", "cm-child-35")}
