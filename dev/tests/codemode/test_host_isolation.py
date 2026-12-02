"""codemode under stock ``plugins.isolation: host`` (Astra review round 2, blocker 1).

In host mode Hermes imports every non-bundled plugin in a per-profile plugin-host process and
reaches its tools over RPC, without the calling agent's ContextVars: codemode there would grant the
host process's whole registry and lose the agent's guardrails, approvals and turn identity. So
codemode refuses to register a callable tool in that process. The plugin-host child is recognised
the way stock ``isolation_mode()`` recognises it (``HOST_PROCESS_ENV``, set in-process here: the
real child would be a Hermes subprocess with this test's home).
"""

import json
import logging

import pytest
from cm_stock import StockHermes


@pytest.fixture
def core_tools(hermes, monkeypatch):
    import toolsets

    monkeypatch.setattr(toolsets, "_HERMES_CORE_TOOLS", list(toolsets._HERMES_CORE_TOOLS))


@pytest.fixture
def host_config(isolated_home):
    import hermes_yaml as yaml

    (isolated_home / "config.yaml").write_text(
        yaml.safe_dump({"plugins": {"enabled": ["codemode"], "isolation": "host"}}), encoding="utf-8")
    return isolated_home


def test_the_stock_host_setting_sends_codemode_to_the_plugin_host(monty, host_config):
    from hermes_cli.plugins import PluginManager
    from hermes_cli.plugins_manifest import PluginManifest

    from cm_stock import PLUGIN_DIRS

    manifest = PluginManifest(name="codemode", key="codemode", source="user", path=str(PLUGIN_DIRS["codemode"]))

    assert PluginManager()._runs_in_plugin_host(manifest) is True


def test_in_the_plugin_host_codemode_registers_no_tool_and_says_why(monty, host_config, monkeypatch, caplog):
    import model_tools
    from hermes_cli.plugin_isolation import HOST_PROCESS_ENV
    from tools.registry import registry

    from codemode import modes

    monkeypatch.setenv(HOST_PROCESS_ENV, "1")
    with caplog.at_level(logging.WARNING):
        hermes = StockHermes(monkeypatch, "codemode")
    try:
        # a restricted agent's turn (grant: read_file only) cannot reach codemode at all
        restricted = model_tools.handle_function_call(
            "codemode", {"code": "await tools.read_file(path='/etc/hosts')"}, task_id="cm-host",
            session_id="cm-host", enabled_tools=["read_file", "codemode"])
        sections = hermes.sections("cm-host")
        entry = registry.get_entry("codemode")
    finally:
        hermes.close()
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]

    assert entry is None
    assert "error" in json.loads(restricted)
    assert not [s for s in sections if modes.prompt_section(bulk=False).strip() in s]
    assert any("plugins.isolation" in w and "host" in w for w in warnings), warnings


def test_a_refused_mandatory_registration_leaves_no_prompt_hook_or_tool_behind(monty, monkeypatch):
    """minor __init__.py:79: register() lets the refusal reach the stock loader, which disposes what
    the plugin had published (its prompt section first of all)."""
    from hermes_cli.plugins import PluginContext
    from tools.registry import registry

    from codemode import modes

    real = PluginContext.register_hook

    def refusing(self, hook_name, callback, *a, **kw):
        if hook_name == "on_session_reset":
            raise ValueError("hook refused")
        return real(self, hook_name, callback, *a, **kw)

    monkeypatch.setattr(PluginContext, "register_hook", refusing)
    hermes = StockHermes(monkeypatch, "codemode")
    try:
        sections = hermes.sections("cm-rollback")
        entry = registry.get_entry("codemode")
        hooks = {name: list(callbacks) for name, callbacks in hermes.manager._hooks.items() if callbacks}
        error = hermes.loaded["codemode"].error
    finally:
        hermes.close()

    assert entry is None and "hook refused" in (error or "")
    assert not [s for s in sections if modes.prompt_section(bulk=False).strip() in s]
    assert not [h for h in hooks if h.startswith("on_session")]


def test_the_shared_catalog_leaves_out_host_only_commands(core_tools, monty, monkeypatch):
    """minor __init__.py:74: every agent-bound script is refused plugin commands, so the stable
    description the model reads never lists them (host calls still discover them in the SDK)."""
    import hermes_cli.plugins as plugins
    from cm_fakes import FakeContext

    import codemode
    from codemode import sdk

    monkeypatch.setattr(plugins, "get_plugin_commands", lambda: {"mb_status": {"description": "Bank status."}})
    ctx = FakeContext()
    codemode.register(ctx)
    try:
        description = ctx.tools["codemode"]["schema"]["description"]
        host = sdk.session_sdk(served=False).resolve("commands.mb_status")
    finally:
        for callback in ctx.unload:
            callback()

    assert "commands.mb_status" not in description and host is not None
