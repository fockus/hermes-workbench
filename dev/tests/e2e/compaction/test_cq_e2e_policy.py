"""The quality engine runs under the user's stock compression policy.

Hermes gives a plugin engine no compression settings ("external engines own compaction policy"), so the
engine reads them itself from the Hermes config, read-only. Checked through host construction: Hermes
discovers the plugin in a private ``HERMES_HOME``, selects ``context.engine: quality`` and builds a real
``AIAgent``. Fake: the main model (a local endpoint); no model call is made.
"""
import pytest
from cq_e2e_host import hermes_home, new_agent, scripted
from cq_fake_provider import FakeProvider

POLICY = ("compression:\n  protect_first_n: 5\n  protect_last_n: 7\n  min_tail_user_messages: 3\n"
          "  tail_mode: legacy\n  target_ratio: 0.3\n  abort_on_summary_failure: true\n"
          "  proactive_prune_tokens: 50000\n  proactive_prune_min_result_chars: 12000\n"
          "  proactive_prune_min_reclaim_tokens: 9000\n")


@pytest.fixture(autouse=True)
def clean_plugins():
    yield
    import hermes_cli.plugins as host_plugins

    host_plugins._reset_plugin_managers_for_tests()


def test_engine_built_by_the_host_carries_the_configured_compression_policy(monkeypatch, tmp_path):
    home = hermes_home(monkeypatch, tmp_path, config=POLICY)
    before = (home / "config.yaml").read_bytes()

    with FakeProvider(scripted([])) as provider:
        engine = new_agent(provider, "e2e-policy").context_compressor

    assert type(engine).__name__ == "QualityCompressor"
    assert (engine.protect_first_n, engine.protect_last_n, engine.min_tail_user_messages) == (5, 7, 3)
    assert (engine.tail_mode, engine.summary_target_ratio, engine.abort_on_summary_failure) == ("legacy", 0.3, True)
    assert (engine.proactive_prune_tokens, engine.proactive_prune_min_result_chars,
            engine.proactive_prune_min_reclaim_tokens) == (50000, 12000, 9000)
    assert (engine.threshold_percent, engine.threshold_tokens_cap) == (0.75, 200_000), "the tuned trigger stays"
    assert (home / "config.yaml").read_bytes() == before, "the config is only read"


def test_engine_keeps_stock_defaults_when_the_config_sets_no_policy(monkeypatch, tmp_path):
    hermes_home(monkeypatch, tmp_path)

    with FakeProvider(scripted([])) as provider:
        engine = new_agent(provider, "e2e-policy-default").context_compressor

    assert (engine.protect_first_n, engine.protect_last_n, engine.min_tail_user_messages, engine.tail_mode) == (
        3, 20, 1, "lean")
    assert (engine.proactive_prune_tokens, engine.proactive_prune_min_result_chars,
            engine.proactive_prune_min_reclaim_tokens, engine.abort_on_summary_failure) == (0, 8000, 4096, False)
