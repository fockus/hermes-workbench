"""Agent API spawns (REQ-031): one shared limiter and status across callers, model/effort overrides,
provider and per-root caps, queued-run promotion and the plugin-published parts."""

import types
from pathlib import Path

import sa_api_fakes
from sa_api_fakes import BOT, fake_harness, StockLikeDelegate, sync_routed
from sa_fakes import FakeDelegateRunner

# the shared fixtures, bound in this module so pytest finds them (autouse ones apply to every test here)
fresh_process = sa_api_fakes.fresh_process
registry = sa_api_fakes.registry
routed = sa_api_fakes.routed
workspace = sa_api_fakes.workspace


def test_workflow_and_ultracode_spawns_share_one_limiter_and_status(registry, routed):
    from subagents.api import SubagentsAPI
    from subagents.limiter import get_limiter

    launcher, stock = routed
    workflow, ultracode = (SubagentsAPI(registry=registry, launcher=launcher) for _ in range(2))
    results = [workflow.spawn("general-purpose", "wf %d" % n, background=True, root_task="wf") for n in range(3)]
    results += [ultracode.spawn("general-purpose", "uc %d" % n, background=True, root_task="uc") for n in range(2)]
    assert [r.status for r in results] == ["running"] * 4 + ["queued"]  # 4 per (unknown) provider, one limiter
    assert stock.children == 4 and "\n" not in results[-1].line and "queued" in results[-1].line.lower()
    assert workflow.limiter() is ultracode.limiter() is get_limiter()
    assert [len(workflow.status("wf")), len(workflow.status("uc")), len(ultracode.status())] == [3, 2, 5]
    assert [s["status"] for s in ultracode.status("uc")] == ["running", "queued"]


def test_model_and_effort_overrides_reach_the_delegation_route(registry, monkeypatch):
    from subagents.api import SubagentsAPI
    from subagents.provider import SubagentsProvider

    stock = StockLikeDelegate(monkeypatch, provider=SubagentsProvider(registry))
    schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}}
    result = SubagentsAPI(registry=registry).spawn("reader", "summarise", name="scout", model="kimi", effort="low",
                                                   schema=schema, background=True, root_task="wf")
    assert result.status == "running"
    (call,), (route,) = stock.calls, stock.routes
    assert call["tasks"][0]["agent_type"] == "reader" and call["tasks"][0]["name"] == "scout"
    assert call["output_schema"] == schema and call["background"] is True
    assert (route["provider"], route["model"], route["reasoning_effort"]) == ("opencode-go", "kimi-k3", "low")


def test_concurrent_spawns_never_pass_the_provider_cap(registry, routed):
    from subagents.api import SubagentsAPI
    from subagents.limiter import get_limiter

    launcher, stock = routed
    for n in range(3):
        get_limiter().acquire("busy-%d" % n, provider="opencode-go")
    api = SubagentsAPI(registry=registry, launcher=launcher)
    late = []
    stock.between.append(lambda: late.append(api.spawn("reader", "second", model="kimi", background=True)))
    first = api.spawn("reader", "first", model="kimi", background=True)
    assert list(get_limiter()._running.values()).count("opencode-go") == 4
    assert (first.status, late[0].status) == ("running", "queued")
    assert first.subagent_id == "sa-0-00000001"


def test_a_spawn_without_a_root_task_is_still_capped_per_root(registry, monkeypatch):
    from subagents.api import SubagentsAPI
    from subagents.limiter import get_limiter

    fake_harness(monkeypatch)
    get_limiter().per_root = 1
    api = SubagentsAPI(registry=registry)
    assert api.spawn("codexer", "one").status == "done"
    second = api.spawn("codexer", "two")
    assert second.status == "failed" and "limit" in second.line


def test_a_queued_run_promoted_at_once_stays_promoted(registry, monkeypatch):
    from subagents.api import SubagentsAPI
    from subagents.limiter import get_limiter

    fake_harness(monkeypatch)
    for n in range(4):
        get_limiter().acquire("busy-%d" % n, provider="codex")
    api = SubagentsAPI(registry=registry)
    admit = api._admit

    def admit_then_free(*args):  # a running agent stops right after the limiter queued this one
        verdict = admit(*args)
        api._launcher._start(get_limiter().release("busy-0"))
        return verdict

    monkeypatch.setattr(api, "_admit", admit_then_free)
    api.spawn("codexer", "port it")
    assert api.status()[0]["status"] == "promoted"


def test_a_queued_run_whose_lease_was_promoted_before_it_was_recorded_is_promoted(registry, monkeypatch):
    from subagents.api import SubagentsAPI
    from subagents.launch import LEDGER
    from subagents.limiter import get_limiter

    fake_harness(monkeypatch)
    for n in range(4):
        get_limiter().acquire("busy-%d" % n, provider="codex")
    api = SubagentsAPI(registry=registry)
    admit = api._admit

    def admit_then_pop(run, *args):  # Launcher._start popped the lease and fired the callback it had then
        verdict = admit(run, *args)
        with LEDGER.lock:
            LEDGER.queued.pop(run["id"])
        return verdict

    monkeypatch.setattr(api, "_admit", admit_then_pop)
    api.spawn("codexer", "port it")
    assert api.status()[0]["status"] == "promoted"


def test_an_explicit_root_task_counts_on_the_stock_route_under_that_root(registry, monkeypatch):
    from subagents.api import SubagentsAPI
    from subagents.limiter import get_limiter

    launcher, stock = sync_routed(registry, monkeypatch)
    result = SubagentsAPI(registry=registry, launcher=launcher).spawn("general-purpose", "wf", root_task="workflow")
    assert result.status == "done"
    assert get_limiter()._roots.get("workflow") == 1 and not get_limiter()._roots.get(BOT)
    assert launcher.callers.get("child-1").root == "workflow"


def test_a_background_stock_child_keeps_its_subagent_id(registry, monkeypatch):
    from subagents.api import SubagentsAPI

    FakeDelegateRunner(monkeypatch, {"status": "dispatched", "delegation_id": "d-1", "subagent_ids": ["sa-0-ab12cd34"]})
    result = SubagentsAPI(registry=registry).spawn("reader", "check it", background=True)
    assert (result.status, result.subagent_id) == ("running", "sa-0-ab12cd34")


def test_default_api_uses_the_plugin_published_parts(registry, monkeypatch):
    from subagents.api import PluginParts, SubagentsAPI
    from subagents.limiter import process_shared

    from hermes_constants import get_hermes_home

    messenger, launcher = object(), types.SimpleNamespace(callers=None)
    process_shared("api_parts", dict)[str(get_hermes_home())] = PluginParts(messenger, launcher, lambda: "/ws")
    api = SubagentsAPI(registry=registry)
    assert (api.messenger, api._launcher, api._cwd()) == (messenger, launcher, "/ws")


def test_registering_the_plugin_publishes_its_parts_for_the_default_api(registry):
    import subagents
    from sa_fakes import FakeContext
    from subagents.api import SubagentsAPI

    ctx = FakeContext()
    ctx.session_cwd = lambda: "/project"
    subagents.register(ctx)
    api = SubagentsAPI(registry=registry)
    assert api.messenger is ctx.tools["send_message"].handler.__self__ and api._cwd() == "/project"
    assert api._launcher is api.messenger.slots


def test_plugin_parts_are_kept_per_hermes_home(registry, monkeypatch, isolated_home):
    from hermes_constants import get_hermes_home

    from subagents.api import PluginParts, SubagentsAPI
    from subagents.limiter import process_shared

    other = types.SimpleNamespace(callers=None)
    process_shared("api_parts", dict)["/some/other/profile"] = PluginParts(object(), other, lambda: "/b")
    api = SubagentsAPI(registry=registry)
    assert api._launcher is not other and api._cwd() != "/b"
    assert str(get_hermes_home()) not in process_shared("api_parts", dict)


def test_the_plugin_entry_point_does_not_import_the_api():
    import ast

    source = (Path(__file__).resolve().parents[2] / "subagents" / "__init__.py").read_text(encoding="utf-8")
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            assert all(alias.name.split(".")[-1] != "api" for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert (node.module or "").split(".")[-1] != "api" and "api" not in [a.name for a in node.names]
