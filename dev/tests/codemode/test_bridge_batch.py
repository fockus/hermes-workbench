"""How the bridge runs a batch (Astra review round 1): it stops starting calls once the script is
stopped, and it keeps Hermes's per-batch worker caps. Real Monty, the real bridge, planner and
``handle_function_call``; tool handlers are recorders on registry entries."""

import json
import threading
import time
from types import SimpleNamespace

import pytest


class Recorder:
    def __init__(self):
        self.ran, self.active, self.peak = [], 0, 0
        self.lock, self.entered, self.release = threading.Lock(), threading.Event(), threading.Event()

    def handler(self, name, block=False, delay=0.0):
        def run(args, **kw):
            with self.lock:
                self.ran.append(name)
                self.active += 1
                self.peak = max(self.peak, self.active)
            try:
                if block:
                    self.entered.set()
                    self.release.wait(20)
                time.sleep(delay)
                return json.dumps({"who": name})
            finally:
                with self.lock:
                    self.active -= 1
        return run


@pytest.fixture
def rec(hermes, monkeypatch):
    from tools.registry import registry

    recorder, added = Recorder(), []

    def add(name, **kw):
        schema = {"name": name, "description": "batch test %s" % name,
                  "parameters": {"type": "object", "properties": {}, "required": []}}
        registry.register(name=name, toolset="cm-batch", schema=schema, handler=recorder.handler(name, **kw),
                          description=schema["description"])
        added.append(name)

    recorder.add = add
    recorder.mp = monkeypatch
    yield recorder
    recorder.release.set()
    for name in added:
        registry.deregister(name)


@pytest.fixture
def executor(monty, rec):
    from codemode import executor as ex
    from codemode import sdk
    from tools.registry import registry

    runner = ex.Executor(monty.binary, lambda: sdk.build_sdk(registry.get_all_entries(), {}, {}))
    yield runner
    runner.close()


def test_a_session_end_while_the_first_call_waits_never_starts_the_later_calls_of_its_batch(executor, rec):
    from codemode.bridge import Bridge

    rec.add("cm_cn_block", block=True)
    rec.add("cm_cn_write")
    box = SimpleNamespace()
    code = "import asyncio\nawait asyncio.gather(tools.cm_cn_block(), tools.cm_cn_write(), tools.cm_cn_write())"
    worker = threading.Thread(target=lambda: setattr(box, "out", executor.run("cn-1", code, Bridge("cn-1"))))

    worker.start()
    assert rec.entered.wait(20)
    executor.end_session("cn-1")
    rec.release.set()
    worker.join(20)
    time.sleep(0.3)

    from codemode.result import shape

    summary = json.loads(shape(box.out, "cn-1").to_json())["error"]
    assert rec.ran == ["cm_cn_block"]
    assert "session ended" in box.out.error
    assert box.out.calls == ["tools.cm_cn_block"]  # the skipped writes were never started
    assert summary.rstrip().endswith("nested calls started (1): tools.cm_cn_block")


def test_a_hung_host_call_never_holds_the_script_after_its_session_ends(executor, rec):
    from codemode.bridge import Bridge

    rec.add("cm_hang", block=True)  # never returns until the test's teardown
    box = SimpleNamespace()
    worker = threading.Thread(target=lambda: setattr(box, "out", executor.run("cn-h", "await tools.cm_hang()",
                                                                              Bridge("cn-h"))), daemon=True)

    worker.start()
    assert rec.entered.wait(20)
    executor.end_session("cn-h")
    worker.join(5)
    held = worker.is_alive()
    again = executor.run("cn-h", "1 + 1", Bridge("cn-h"))

    assert not held and "session ended" in box.out.error
    assert again.error is None and again.value == 2


def test_a_gathered_image_batch_keeps_the_configured_image_request_limit(executor, rec, monkeypatch):
    import hermes_cli.config as config
    from codemode.bridge import Bridge
    from tools.registry import registry

    monkeypatch.setattr(config, "load_config", lambda *a, **k: {"image_gen": {"max_parallel_requests": 1}})
    entry = registry.get_entry("image_generate")
    monkeypatch.setattr(entry, "handler", rec.handler("image_generate", delay=0.2))
    monkeypatch.setattr(entry, "is_async", False)
    prompts = ", ".join('tools.image_generate(prompt="p%d")' % i for i in range(3))

    out = executor.run("cn-img", "import asyncio\nawait asyncio.gather(%s)\n1" % prompts, Bridge("cn-img"))

    assert out.error is None and rec.ran == ["image_generate"] * 3
    assert rec.peak == 1
