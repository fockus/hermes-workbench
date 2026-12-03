"""Monty executor, limits and pre-run type check (spec Task 6; REQ-003, REQ-004, REQ-017, REQ-018,
REQ-019, REQ-033).

Real Monty from this interpreter's ``codemode/.deps`` folder; the only fake is the tool side: a
dispatcher that answers SDK calls from plain functions and records what ran.
"""

import threading
import time
from types import SimpleNamespace

import pytest

ECHO = {"type": "object", "properties": {"i": {"type": "integer"}}, "required": ["i"]}
GATE = {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}


class FakeDispatch:
    """Answers SDK calls by short name; ``slow`` waits on the host before answering."""

    def __init__(self, slow: float = 0.0):
        self.ran: list[tuple[str, dict]] = []
        self.slow, self.gates = slow, {"release": threading.Event()}
        self.lock = threading.Lock()

    def __call__(self, calls):
        out = []
        for call in calls:
            args = call.tool.arguments(call.args, call.kwargs)
            with self.lock:
                self.ran.append((call.name, args))
            if call.name == "tools.cm_gate":
                self.gates.setdefault(args["name"], threading.Event()).set()
                self.gates["release"].wait(30)
            time.sleep(self.slow)
            out.append({"i": args.get("i"), "name": args.get("name")})
        return out

    def count(self, name: str) -> int:
        return len([n for n, _ in self.ran if n == name])


def entered(gates: dict, name: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if name in gates and gates[name].is_set():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def executor(monty):
    from codemode import executor as ex
    from codemode import sdk

    entries = [SimpleNamespace(name=name, toolset="cm-fake", schema={"description": name, "parameters": params})
               for name, params in (("cm_echo", ECHO), ("cm_gate", GATE), ("clarify", ECHO))]
    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk(entries, {}, {}))
    yield runner
    runner.close()


def test_sandbox_refuses_env_and_forbidden_import_with_their_line(executor):
    tools = FakeDispatch()

    env = executor.run("s-env", 'x = 1\nimport os\nos.environ.get("HOME")', tools)
    imp = executor.run("s-imp", "x = 1\ny = 2\nimport requests\n", tools)
    summed = executor.run("s-sum", "a = await tools.cm_echo(i=2)\nb = await tools.cm_echo(i=3)\na['i'] + b['i']", tools)

    assert "os.environ" in env.error and "line 3" in env.error
    assert "requests" in imp.error and "main.py:3:" in imp.error
    assert summed.error is None and summed.value == 5 and summed.calls == ["tools.cm_echo", "tools.cm_echo"]


def test_session_repl_keeps_variables_and_another_session_does_not_see_them(executor):
    tools = FakeDispatch()

    executor.run("s-keep", "kept = 41\ndef inc(v):\n    return v + 1", tools)
    second = executor.run("s-keep", "inc(kept)", tools)
    other = executor.run("s-other", "kept", tools)

    assert second.value == 42
    assert "kept" in other.error


def test_exhausted_suspension_budget_renews_the_repl_with_a_warning(executor, monkeypatch):
    from codemode import executor as ex

    monkeypatch.setattr(ex, "SUSPENSION_BUDGET", 2)
    tools = FakeDispatch()

    first = executor.run("s-budget", "budget_v = 1\nawait tools.cm_echo(i=1)\nbudget_v", tools)
    renewed = executor.run("s-budget", "budget_v", tools)

    assert first.value == 1 and first.warnings == []
    assert any("fresh REPL" in w for w in renewed.warnings)
    assert "budget_v" in renewed.error


def test_second_concurrent_script_runs_in_a_stateless_repl_and_a_third_waits(executor):
    tools, holder_tools = FakeDispatch(), FakeDispatch()
    executor.run("s-conc", "conc_var = 7", tools)
    boxes = {}

    def start(key: str, code: str, dispatch: FakeDispatch) -> None:
        box = boxes[key] = SimpleNamespace(out=None)
        box.thread = threading.Thread(target=lambda: setattr(box, "out", executor.run("s-conc", code, dispatch)))
        box.thread.start()

    start("first", 'await tools.cm_gate(name="a")\nconc_var', tools)
    assert entered(tools.gates, "a", 20)
    start("second", 'await tools.cm_gate(name="b")\n2', tools)
    second_ran = entered(tools.gates, "b", 20)
    start("third", 'await tools.cm_gate(name="c")\n3', tools)
    third_overlapped = entered(tools.gates, "c", 1.5)
    tools.gates["release"].set()
    for key in ("first", "second", "third"):
        boxes[key].thread.join(60)
    start("holder", 'await tools.cm_gate(name="h")\n1', holder_tools)
    assert entered(holder_tools.gates, "h", 20)
    stateless = executor.run("s-conc", "conc_var", holder_tools)
    holder_tools.gates["release"].set()
    boxes["holder"].thread.join(60)

    assert second_ran and not third_overlapped
    assert [boxes[k].out.value for k in ("first", "second", "third", "holder")] == [7, 2, 3, 1]
    assert "conc_var" in stateless.error


def test_call_limit_stops_the_script_at_100_with_a_split_suggestion(executor):
    tools = FakeDispatch()

    out = executor.run("s-calls", "for i in range(150):\n    await tools.cm_echo(i=i)\n1", tools)

    assert tools.count("tools.cm_echo") == 100
    assert "100" in out.error and "split" in out.error.lower()


def test_pragma_lowers_the_call_limit_and_clamps_to_the_ceiling(executor):
    from codemode import limits

    tools = FakeDispatch()
    out = executor.run("s-pragma", "# codemode: calls=5\nfor i in range(10):\n    await tools.cm_echo(i=i)\n1", tools)
    raised, notes = limits.parse_pragma("# codemode: seconds=600 calls=5000\n1")

    assert tools.count("tools.cm_echo") == 5 and out.error
    assert raised.seconds == 600 and raised.calls == limits.CEILING.calls and notes


def test_idle_loop_hits_the_time_limit_and_the_session_gets_a_fresh_repl(executor):
    tools = FakeDispatch()
    executor.run("s-loop", "loop_var = 1", tools)

    start = time.monotonic()
    out = executor.run("s-loop", "# codemode: seconds=1\nwhile True:\n    pass\n", tools)
    elapsed = time.monotonic() - start
    after = executor.run("s-loop", "1 + 1", tools)

    assert elapsed < 10
    assert "time limit" in out.error and "split" in out.error.lower()
    assert after.value == 2


def test_time_awaiting_tools_does_not_count_toward_the_limit(executor):
    tools = FakeDispatch(slow=0.8)

    out = executor.run("s-wait", "# codemode: seconds=1\na = await tools.cm_echo(i=1)\nb = await tools.cm_echo(i=2)\n"
                                 "a['i'] + b['i']", tools)

    assert out.error is None and out.value == 3


def test_memory_limit_stops_a_large_allocation(executor):
    out = executor.run("s-mem", 'x = "a" * (300 * 1024 * 1024)\nlen(x)', FakeDispatch())

    assert "memory" in out.error.lower()


def test_misspelled_tool_or_argument_is_refused_before_any_call_also_later(executor):
    tools = FakeDispatch()
    executor.run("s-typo", "await tools.cm_echo(i=0)\ndef helper():\n    return 1", tools)
    before = len(tools.ran)

    typo = executor.run("s-typo", "a = await tools.cm_echo(i=1)\nb = await tools.raed_file(path='x')\n", tools)
    bad_arg = executor.run("s-typo", "a = await tools.cm_echo(i=1)\nb = await tools.cm_echo(wrong_arg=2)\n", tools)
    repl_name = executor.run("s-typo", "a = await tools.cm_echo(i=1)\nb = helpr()\n", tools)

    assert len(tools.ran) == before
    assert "raed_file" in typo.error and "main.py:2:" in typo.error
    assert "wrong_arg" in bad_arg.error and "main.py:2:" in bad_arg.error
    assert "helpr" in repl_name.error and "main.py:2:" in repl_name.error


def test_stop_listed_tool_is_refused_with_call_it_directly(executor):
    tools = FakeDispatch()

    out = executor.run("s-direct", 'x = 1\nawait tools.clarify(i=1)', tools)

    assert "tools.clarify" in out.error and "call it directly" in out.error and "line 2" in out.error
    assert tools.ran == []


def test_call_limit_stop_cannot_be_swallowed_and_later_calls_are_refused(executor):
    tools = FakeDispatch()
    code = ("# codemode: calls=3\ncaught = []\nfor i in range(6):\n    try:\n        await tools.cm_echo(i=i)\n"
            "    except BaseException as exc:\n        caught.append(str(exc))\nlen(caught)")

    out = executor.run("s-catch", code, tools)

    assert tools.count("tools.cm_echo") == 3 and out.calls == ["tools.cm_echo"] * 3
    assert out.value == 3 and out.error.startswith("call limit reached: 3 nested calls ran")


def test_call_limit_message_counts_the_calls_that_ran(executor):
    tools = FakeDispatch()
    calls = ", ".join("tools.cm_echo(i=%d)" % i for i in range(8))

    out = executor.run("s-count", "# codemode: calls=5\nimport asyncio\nawait asyncio.gather(%s)" % calls, tools)

    ran = tools.count("tools.cm_echo")
    assert ran == len(out.calls) <= 5
    assert out.error.startswith("call limit reached: %d nested calls ran (limit 5)" % ran)


def test_session_repl_renews_before_a_script_its_budget_might_not_finish(executor, monkeypatch):
    from codemode import executor as ex

    monkeypatch.setattr(ex, "SUSPENSION_BUDGET", 50)
    tools = FakeDispatch()
    loop = "# codemode: calls=10\nfor i in range(10):\n    await tools.cm_echo(i=i)\nkept_b = 1\n1"

    first = executor.run("s-renew", loop, tools)
    second = executor.run("s-renew", loop, tools)
    third = executor.run("s-renew", loop, tools)

    assert [o.error for o in (first, second, third)] == [None, None, None]
    assert tools.count("tools.cm_echo") == 30
    assert first.warnings == [] and any("fresh REPL" in w for w in second.warnings + third.warnings)


@pytest.mark.parametrize("value", ["inf", "nan", "-inf", "1e999"])
def test_pragma_ignores_non_finite_values(value):
    from codemode import limits

    got, notes = limits.parse_pragma("# codemode: seconds=%s calls=7\n1" % value)

    assert got.seconds == limits.DEFAULT_LIMITS.seconds and got.calls == 7
    assert len(notes) == 1 and "ignored" in notes[0]


def test_setup_beat_stays_a_direct_tool(executor):
    from codemode import sdk

    out = executor.run("s-beat", "await tools.setup_beat()", FakeDispatch())

    assert "setup_beat" in sdk.STOP_LIST
    assert "call it directly" in out.error and out.calls == []


def test_renewal_counts_the_suspensions_sdk_imports_take_so_every_permitted_call_completes(executor, monkeypatch):
    from codemode import executor as ex

    monkeypatch.setattr(ex, "SUSPENSION_BUDGET", 40)
    tools = FakeDispatch()
    loop = "# codemode: calls=10\nfor i in range(10):\n    await tools.cm_echo(i=i)\n1"
    imported = "# codemode: calls=10\nimport json\nimport tools\nfrom tools import cm_echo\n" + loop.split("\n", 1)[1]

    first = executor.run("s-renew-imp", loop, tools)
    second = executor.run("s-renew-imp", imported, tools)

    assert (first.error, second.error) == (None, None)
    assert tools.count("tools.cm_echo") == 20


def test_an_application_error_that_mentions_a_limit_keeps_the_session_repl(executor):
    executor.run("s-msg", "kept = 7", FakeDispatch())

    suspension = executor.run("s-msg", 'raise ValueError("suspension limit 5 exceeded")', FakeDispatch())
    timeout = executor.run("s-msg", 'raise TimeoutError("feed time limit exceeded: 2s > 1s")', FakeDispatch())
    kept = executor.run("s-msg", "kept", FakeDispatch())

    assert "suspension limit 5" in suspension.error and "feed time limit" in timeout.error
    assert "fresh REPL" not in suspension.error + timeout.error and timeout.stopped is None
    assert kept.value == 7


def test_a_huge_integer_call_pragma_is_clamped_not_raised():
    from codemode import limits

    got, notes = limits.parse_pragma("# codemode: calls=%s\n1" % ("9" * 310))

    assert got.calls == limits.CEILING.calls and len(notes) == 1 and "ceiling" in notes[0]
