"""With the watchdog off (the default, and the live user config) keep-going behaves exactly as it did
before the watchdog existed (Astra review round 2: keep-going is live).

The reference is the frozen pre-watchdog plugin (``tests/kg/kg_pre_watchdog_keep_going.py``, commit
3005329). Both plugins are registered on identical hosts, one shaped like the pre-change tests' host (no
``get_config``) and one like Hermes's PluginContext with no watchdog setting, then driven by the same long
seeded sequence of hook events over several sessions (user turns, keep-going's own continuations, todo
results, verify gates, turn ends, delegated children, failed injections). Every hook return value, every
injected continuation and the registered hook set must be identical, and nothing may be written to the
Hermes home.
"""
import importlib.util
import json
import random
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent
CURRENT, BASELINE = ROOT.parent / "keep-going" / "__init__.py", ROOT / "kg" / "kg_pre_watchdog_keep_going.py"
ANSWERS = ("Done with step one.", "Should I continue?", "I am blocked on the API key.", "Нужно ваше решение",
           "Working on it", "", None, "Step two finished. What next?")
STATUSES = ("pending", "in_progress", "completed", "cancelled")


class Host:
    def __init__(self, inject_ok, with_config):
        self.hooks, self.calls, self.inject_ok = [], [], inject_ok
        if with_config:
            self.get_config = lambda key, default=None: default

    def register_hook(self, name, callback, **kwargs):
        self.hooks.append((name, callback))

    def inject_message(self, content, role="user", **kwargs):
        self.calls.append(("inject", content, role))
        return self.inject_ok[0]


def load(path, name):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def events(seed, n=3000):
    rnd = random.Random(seed)
    sessions = ["s1", "s2", "s3"]
    for _ in range(n):
        session = rnd.choice(sessions)
        kind = rnd.choice(("user", "user", "kg", "child", "todo", "todo", "legacy", "garbage", "other_tool",
                           "verify", "verify", "end", "end", "inject"))
        if kind == "user":
            yield "pre_llm_call", dict(session_id=session, user_message=rnd.choice(("fix it", "go on", "")),
                                       parent_session_id="")
        elif kind == "kg":
            yield "pre_llm_call", dict(session_id=session, user_message="[keep-going] continue", parent_session_id="")
        elif kind == "child":
            yield "pre_llm_call", dict(session_id="child-%d" % rnd.randrange(3), user_message="sub task",
                                       parent_session_id=session)
        elif kind in ("todo", "legacy"):
            todos = [{"id": str(i), "content": "item %d" % i, "status": rnd.choice(STATUSES)}
                     for i in range(rnd.randrange(4))]
            yield "post_tool_call", dict(tool_name="todo_list" if kind == "todo" else "todo", args={},
                                         session_id=rnd.choice(sessions + ["child-0"]),
                                         result=json.dumps({"todos": todos, "revision": rnd.randrange(5)}))
        elif kind == "garbage":
            yield "post_tool_call", dict(tool_name="todo_list", args={}, session_id=session,
                                         result=rnd.choice(("not json", '{"x": 1}', None, "[]")))
        elif kind == "other_tool":
            yield "post_tool_call", dict(tool_name="terminal", args={"command": "ls"}, session_id=session,
                                         result='{"output": "a", "exit_code": 0}')
        elif kind == "verify":
            yield "pre_verify", dict(session_id=rnd.choice(sessions + ["child-1"]), attempt=0,
                                     final_response=rnd.choice(ANSWERS), changed_paths=["a.py"])
        elif kind == "end":
            yield "post_llm_call", dict(session_id=rnd.choice(sessions + ["child-2"]),
                                        assistant_response=rnd.choice(ANSWERS))
        else:
            yield "inject_ok", rnd.random() < 0.7


def drive(path, name, seed, with_config):
    inject_ok = [True]
    host = Host(inject_ok, with_config)
    load(path, name).register(host)
    callbacks = dict(host.hooks)
    for hook, kwargs in events(seed):
        if hook == "inject_ok":
            inject_ok[0] = kwargs
            continue
        host.calls.append((hook, callbacks[hook](**kwargs)))
    return [name for name, _ in host.hooks], host.calls


@pytest.mark.parametrize("with_config", [False, True], ids=["pre-change host", "plugin context, no watchdog"])
@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
def test_watchdog_off_keep_going_matches_the_pre_watchdog_plugin_event_for_event(monkeypatch, tmp_path, seed,
                                                                                  with_config):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "hermes"))
    monkeypatch.delenv("HERMES_KANBAN_TASK", raising=False)
    old_hooks, old_calls = drive(BASELINE, "kg_compat_baseline", seed, with_config)
    new_hooks, new_calls = drive(CURRENT, "kg_compat_current", seed, with_config)

    assert new_hooks == old_hooks == ["pre_llm_call", "post_tool_call", "pre_verify", "post_llm_call"]
    assert new_calls == old_calls
    assert any(c[0] == "inject" for c in old_calls) and any(c[0] == "pre_verify" and c[1] for c in old_calls)
    assert not (tmp_path / "hermes").exists(), "nothing is written to the Hermes home"
