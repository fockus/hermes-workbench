"""Nested call bridge (spec Task 7; REQ-007, REQ-011, REQ-012, REQ-013).

Real Monty, the real Hermes ``handle_function_call``, batch planner and registry. Only the edges
are stand-ins: tool handlers (recorders on the registry entries) and the plugin hook listeners
(``hermes_cli.plugins.invoke_hook``), so Hermes's own pre_tool_call directive handling, ACP edit
approval and transform_tool_result run as they do for direct calls.
"""

import json
import threading
import time
from types import SimpleNamespace

import pytest

DENY = "cm-bridge-denied-by-user-4471"


class Recorder:
    """Tool handlers that record when they ran (start, end, thread) and how many ran at once."""

    def __init__(self, monkeypatch, registry):
        self.mp, self.registry = monkeypatch, registry
        self.calls: list[dict] = []
        self.added: list[str] = []
        self.active = self.peak = 0
        self.lock = threading.Lock()

    def handler(self, name, fn, delay=0.0):
        def run(args, **kw):
            call = {"name": name, "args": dict(args or {}), "session": kw.get("session_id"),
                    "start": time.monotonic(), "thread": threading.current_thread().name}
            with self.lock:
                self.calls.append(call)
                self.active += 1
                self.peak = max(self.peak, self.active)
            try:
                time.sleep(delay)
                out = fn(dict(args or {}))
            finally:
                with self.lock:
                    self.active -= 1
                call["end"] = time.monotonic()
            return out if isinstance(out, str) else json.dumps(out)
        return run

    def override(self, name, fn, delay=0.0):
        entry = self.registry.get_entry(name)
        self.mp.setattr(entry, "handler", self.handler(name, fn, delay))
        self.mp.setattr(entry, "is_async", False)

    def add(self, name, fn, delay=0.0):
        schema = {"name": name, "description": "Bridge test tool %s." % name,
                  "parameters": {"type": "object", "properties": {}, "required": []}}
        self.registry.register(name=name, toolset="cm-bridge", schema=schema, handler=self.handler(name, fn, delay),
                               description=schema["description"])
        self.added.append(name)

    def ran(self, name):
        return [c for c in self.calls if c["name"] == name]


@pytest.fixture
def tools(hermes, monkeypatch):
    from tools.registry import registry

    rec = Recorder(monkeypatch, registry)
    yield rec
    for name in rec.added:
        registry.deregister(name)


@pytest.fixture
def hooks(hermes, monkeypatch):
    """Plugin hook listeners: every pre_tool_call is logged; ``block`` may wait and veto,
    ``transform`` may replace a result."""
    import hermes_cli.lifecycle as lifecycle
    import hermes_cli.plugins as plugins

    host = SimpleNamespace(pre=[], block=None, transform=None, lock=threading.Lock())
    invoke_hook, has_hook = plugins.invoke_hook, lifecycle.has_hook

    def invoke(name, **kw):
        if name == "pre_tool_call":
            with host.lock:
                host.pre.append((kw["tool_name"], kw.get("session_id"), kw.get("task_id")))
            verdict = host.block(kw["tool_name"], kw.get("args") or {}) if host.block else None
            return [verdict] if verdict else []
        if name == "transform_tool_result" and host.transform:
            out = host.transform(kw["tool_name"], kw["result"])
            return [out] if out is not None else []
        return invoke_hook(name, **kw)

    monkeypatch.setattr(plugins, "invoke_hook", invoke)
    monkeypatch.setattr(lifecycle, "has_hook",
                        lambda name: (name == "transform_tool_result" and host.transform is not None) or has_hook(name))
    return host


@pytest.fixture
def commands():
    return {}


@pytest.fixture
def executor(monty, hermes, tools, commands):
    from codemode import executor as ex
    from codemode import sdk
    from tools.registry import registry

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk(registry.get_all_entries(), commands, {}))
    yield runner
    runner.close()


def run(executor, session, code, **ids):
    from codemode.bridge import Bridge

    return executor.run(session, code, Bridge(session, **ids))


def test_every_nested_call_passes_pre_tool_call_with_the_session_ids_and_transform_applies(executor, tools, hooks):
    tools.add("cm_b_one", lambda a: {"v": 1})
    tools.add("cm_b_two", lambda a: {"v": 2})
    hooks.transform = lambda tool, result: (json.dumps({**json.loads(result), "transformed": True})
                                            if tool == "cm_b_one" else None)

    out = run(executor, "cm-b12", 'import asyncio\na = await tools.cm_b_one()\n'
              'b, c = await asyncio.gather(tools.cm_b_two(), tools.cm_b_two())\n[a.get("transformed"), b["v"], c["v"]]',
              task_id="task-b12")

    assert out.error is None and out.value == [True, 2, 2]
    assert sorted(hooks.pre) == sorted([("cm_b_one", "cm-b12", "task-b12")] + [("cm_b_two", "cm-b12", "task-b12")] * 2)
    assert [c["session"] for c in tools.calls] == ["cm-b12"] * 3


def test_gathered_reads_run_up_to_the_hermes_cap_and_patches_to_one_file_run_in_turn(executor, tools, hooks, tmp_path):
    from agent.tool_executor import _MAX_TOOL_WORKERS

    tools.override("read_file", lambda a: {"content": "R:" + a["path"][-7:]}, delay=0.3)
    tools.override("patch", lambda a: {"n": a["new_string"]}, delay=0.3)
    same = str(tmp_path / "same.txt")
    reads = ", ".join("tools.read_file(path=%r)" % str(tmp_path / ("f%02d.txt" % i)) for i in range(20))
    patches = ", ".join('tools.patch(path=%r, old_string="a", new_string="%s")' % (same, n) for n in ("p1", "p2"))

    out = run(executor, "cm-b11", "import asyncio\nres = await asyncio.gather(%s, %s)\nres" % (reads, patches))

    assert out.error is None
    assert out.value == [{"content": "R:f%02d.txt" % i} for i in range(20)] + [{"n": "p1"}, {"n": "p2"}]
    assert min(_MAX_TOOL_WORKERS, 4) <= tools.peak <= _MAX_TOOL_WORKERS
    first, second = sorted((c["start"], c["end"]) for c in tools.ran("patch"))
    assert second[0] >= first[1]
    assert len(hooks.pre) == 22


def test_blocking_hook_wait_is_not_script_time_and_its_denial_reaches_the_script_as_an_error(executor, tools, hooks,
                                                                                            tmp_path):
    tools.override("write_file", lambda a: {"ok": True})
    target = str(tmp_path / "marked.txt")

    def block(tool, args):
        if tool == "write_file":
            time.sleep(2.5)
            return {"action": "block", "message": DENY}
        return None

    hooks.block = block
    code = ('# codemode: seconds=1\ntry:\n    await tools.write_file(path=%r, content="x")\n    r = "written"\n'
            "except Exception as e:\n    r = str(e)\nr" % target)

    out = run(executor, "cm-b13", code)

    assert out.error is None and out.stopped is None
    assert DENY in out.value
    assert tools.ran("write_file") == []


def test_acp_edit_approval_reaches_calls_on_bridge_worker_threads(executor, tools, hooks, tmp_path):
    from acp_adapter.edit_approval import reset_edit_approval_requester, set_edit_approval_requester

    tools.override("write_file", lambda a: {"ok": True})
    asked: list[tuple[str, str]] = []

    def requester(proposal):
        asked.append((proposal.path, threading.current_thread().name))
        return proposal.path.endswith("ok.txt")

    ok, denied = str(tmp_path / "ok.txt"), str(tmp_path / "no.txt")
    code = ("import asyncio\nasync def attempt(path):\n    try:\n        await tools.write_file(path=path, content='x')\n"
            "        return 'ok'\n    except Exception as e:\n        return str(e)\n"
            "await asyncio.gather(attempt(%r), attempt(%r))" % (ok, denied))
    token = set_edit_approval_requester(requester)
    try:
        out = run(executor, "cm-b-acp", code)
    finally:
        reset_edit_approval_requester(token)

    assert out.stopped == "refused" and "Edit approval denied" in out.error  # AGR-048: the no stops the script
    assert sorted(p for p, _ in asked) == sorted([ok, denied])
    assert all(thread != threading.current_thread().name for _, thread in asked)
    assert [c["args"]["path"] for c in tools.ran("write_file")] == [ok]


def test_a_failing_tool_reaches_the_script_as_an_error_with_its_text(executor, tools, hooks):
    def boom(_args):
        raise RuntimeError("boom-bridge-5521")

    tools.add("cm_b_fail", boom)

    out = run(executor, "cm-b-fail", "try:\n    await tools.cm_b_fail()\n    r = 'ok'\nexcept Exception as e:\n"
              "    r = str(e)\nr")

    assert out.error is None and "boom-bridge-5521" in out.value and "cm_b_fail" in out.value


def test_stop_listed_tool_raises_call_it_directly_and_is_never_dispatched(executor, tools, hooks):
    from codemode.bridge import Bridge
    from codemode.repl import Call

    tools.override("clarify", lambda a: {"answer": "yes"})

    direct = Bridge("cm-b7")([Call("tools.clarify", None, (), {"question": "ok?"})])
    scripted = run(executor, "cm-b7", 'await tools.clarify(question="ok?")')

    assert isinstance(direct[0], Exception) and "call it directly" in str(direct[0])
    assert "call it directly" in scripted.error
    assert tools.ran("clarify") == [] and hooks.pre == []


def test_plugin_commands_run_their_handler_with_the_raw_arguments(executor, hooks, commands, monkeypatch):
    import hermes_cli.plugins as plugins

    seen: list[tuple[str, str]] = []

    def handler(raw_args, session_id=""):
        seen.append((raw_args, session_id))
        return "bank ok"

    commands["cm-b-status"] = {"description": "Bridge test command.", "plugin": "cm"}
    monkeypatch.setattr(plugins, "get_plugin_command_handler", lambda name: handler if name == "cm-b-status" else None)

    out = run(executor, "cm-b-cmd", 'await commands.cm_b_status("--brief")')

    assert out.error is None and out.value == "bank ok"
    assert seen == [("--brief", "cm-b-cmd")]


def test_nested_results_bypass_the_compaction_spill_hook_on_every_thread(executor, tools, hooks, tmp_path):
    from compaction.plugin import spill

    tools.override("search_files", lambda a: {"hits": "h" * 20000, "path": a["path"]})
    tools.add("cm_b_big", lambda a: {"text": "t" * 20000})
    hooks.transform = lambda tool, result: spill.transform_tool_result(result=result, session_id="cm-b-spill",
                                                                     tool_call_id="x", tool_name=tool)
    code = ("import asyncio\na, b = await asyncio.gather(tools.search_files(pattern='q', path=%r), "
            "tools.search_files(pattern='q', path=%r))\nc = await tools.cm_b_big()\n"
            "[len(a['hits']), len(b['hits']), len(c['text'])]" % (str(tmp_path / "a"), str(tmp_path / "b")))

    out = run(executor, "cm-b-spill", code)

    assert out.error is None and out.value == [20000, 20000, 20000]
    assert len({c["thread"] for c in tools.ran("search_files")}) == 2
    assert not (spill.spill_root() / "cm-b-spill").exists()
    assert len(spill.transform_tool_result(result="z" * 5000, session_id="cm-b-spill", tool_name="cm_b_big")) < 5000


def test_gathered_calls_hermes_keeps_sequential_run_one_by_one_in_gather_order(executor, tools, hooks):
    from agent.tool_dispatch_helpers import _plan_tool_batch_segments

    for name in ("cm_b_seq_a", "cm_b_seq_b", "cm_b_seq_c"):
        tools.add(name, lambda a, name=name: {"who": name}, delay=0.2)
    probe = [SimpleNamespace(function=SimpleNamespace(name=n, arguments="{}")) for n in ("cm_b_seq_a", "cm_b_seq_b")]
    assert [kind for kind, _ in _plan_tool_batch_segments(probe)] == ["sequential"]

    out = run(executor, "cm-b-seq", "import asyncio\nr = await asyncio.gather(tools.cm_b_seq_c(), tools.cm_b_seq_a(), "
              "tools.cm_b_seq_b())\n[x['who'] for x in r]")

    spans = sorted((c["start"], c["end"], c["name"]) for c in tools.calls)
    assert out.error is None and out.value == ["cm_b_seq_c", "cm_b_seq_a", "cm_b_seq_b"]
    assert [name for _, _, name in spans] == ["cm_b_seq_c", "cm_b_seq_a", "cm_b_seq_b"]
    assert all(later[0] >= earlier[1] for earlier, later in zip(spans, spans[1:]))
    assert tools.peak == 1
