"""The live eval reaches the configured model and refuses to run without code mode (Astra review
round 1, REQ-029). Hermes runtime; the model transport is a stub, nothing is called."""

import argparse
from types import SimpleNamespace


def test_the_production_factory_passes_the_configured_model_and_transport(hermes, monkeypatch, tmp_path):
    import hermes_cli.config as config
    import hermes_cli.runtime_provider as runtime_provider
    import run_agent
    from codemode.eval import live

    seen, built = {}, []
    monkeypatch.setattr(config, "load_config", lambda *a, **k: {"model": {"default": "stub-model-7",
                                                                          "provider": "custom"}})

    def resolve(**kw):
        seen.update(kw)
        return {"provider": "custom", "base_url": "http://127.0.0.1:9/v1", "api_key": "stub-key",
                "api_mode": "chat_completions"}

    monkeypatch.setattr(runtime_provider, "resolve_runtime_provider", resolve)
    monkeypatch.setattr(run_agent, "AIAgent", lambda **kw: built.append(kw) or SimpleNamespace(**kw))  # the agent boundary

    live.hermes_agent("direct", "codemode-eval-direct-x", str(tmp_path))

    assert seen == {"requested": "custom", "target_model": "stub-model-7"}
    assert {k: built[0][k] for k in ("model", "base_url", "api_key", "provider", "api_mode")} == {
        "model": "stub-model-7", "base_url": "http://127.0.0.1:9/v1", "api_key": "stub-key", "provider": "custom",
        "api_mode": "chat_completions"}
    assert built[0]["disabled_toolsets"] == ["codemode", "delegation"] and built[0]["cwd"] == str(tmp_path)


def test_hermes_codemode_eval_refuses_to_start_without_monty(hermes, monkeypatch, tmp_path, capsys):
    import codemode.cli as codemode_cli
    from codemode import deps
    from codemode.eval import cli as eval_cli

    monkeypatch.setattr(deps, "DEPS_ROOT", tmp_path / "no-deps")
    started = []
    monkeypatch.setattr(eval_cli, "run", lambda args, **kw: started.append(args) or 0)
    parser = argparse.ArgumentParser()
    codemode_cli.setup(parser)

    code = codemode_cli.run(lambda key, default=None: default, parser.parse_args(["eval"]))

    printed = capsys.readouterr().out
    assert code != 0 and started == []
    assert "codemode-deps.sh" in printed and "missing" in printed
