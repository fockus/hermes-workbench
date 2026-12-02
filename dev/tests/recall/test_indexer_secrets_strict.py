"""hermes-recall secret hydration, strict checks (I-054 review fixes): an unreadable config, an enabled source
that is not registered, a stale stock mark and a turn lost to a hydration failure never end as "hydrated".
Real Indexer on a temporary home; only the stock hydrate function is replaced where a test needs it to fail."""

import time

import pytest
from rc_world import add_session, msg, write
from test_indexer_secrets import SECRET, Hydrate, _chunks, _stock_work, work  # noqa: F401 - ``work`` is a fixture


@pytest.fixture
def cleanup():
    """Forget the stock state a test planted for ``home`` once it is done."""
    homes = []
    yield homes.append
    from agent.redact_secret_sources import publish_secret_source_values
    from hermes_cli.env_loader import reset_secret_source_cache

    for home in homes:
        reset_secret_source_cache(home)
        publish_secret_source_values(home, {})


def _note(home):
    write(home / ".memory-bank" / "notes" / "n.md", "# N\nsome note about ferries\n")


def test_owner_scope_unreadable_config_refused_not_indexed_then_retried(recall_home, cleanup):
    """Stock ``_load_secrets_config`` returns {} for a broken config.yaml: that is "no sources" to stock, not here."""
    from hermes_recall.indexer import Indexer
    from hermes_recall.indexer_reconcile import SecretsUnavailable

    home = recall_home / "profiles" / "work"
    cleanup(home)
    write(home / "config.yaml", "secrets: [unclosed\n  command: {\n")
    _note(home)
    ix = Indexer(recall_home)
    try:
        with pytest.raises(SecretsUnavailable) as raised:
            ix.reconcile("work")

        assert raised.value.profile == "work" and _chunks(ix.index("work")) == 0 and not ix.hydrated

        write(home / "config.yaml", "secrets:\n  command:\n    enabled: false\n")  # repaired
        ix.reconcile("work")

        assert _chunks(ix.index("work")) > 0
    finally:
        ix.close()


def test_owner_scope_enabled_source_not_registered_refused(recall_home, cleanup):
    """A source enabled in config whose module failed to load is not in the registry: not a success."""
    from hermes_recall.indexer import Indexer
    from hermes_recall.indexer_reconcile import SecretsUnavailable

    home = recall_home / "profiles" / "work"
    cleanup(home)
    write(home / "config.yaml", "secrets:\n  vaultx:\n    enabled: true\n")
    _note(home)
    ix = Indexer(recall_home)
    try:
        with pytest.raises(SecretsUnavailable) as raised:
            ix.reconcile("work")

        assert "vaultx" in raised.value.reason and _chunks(ix.index("work")) == 0
    finally:
        ix.close()


def test_owner_scope_stale_applied_mark_is_not_taken_as_success(recall_home, cleanup):
    """``_apply_external_secret_sources`` also marks the process home after a failed fetch; that mark is stale."""
    from hermes_cli import env_loader
    from hermes_constants import hermes_home_key
    from hermes_recall.indexer import Indexer
    from hermes_recall.indexer_reconcile import SecretsUnavailable

    home = _stock_work(recall_home, "exit 1")
    cleanup(home)
    _note(home)
    env_loader._APPLIED_HOMES.add(hermes_home_key(home))
    ix = Indexer(recall_home)
    try:
        with pytest.raises(SecretsUnavailable):
            ix.reconcile("work")

        assert _chunks(ix.index("work")) == 0 and not ix.hydrated
    finally:
        ix.close()


def test_turn_lost_to_hydration_failure_returns_after_a_later_turn_and_catch_up(recall_home, work, monkeypatch):  # noqa: F811
    """Turn A fails (secrets down), turn B of the same session lands and moves the mark past state.db's time:
    the session is marked incomplete, so catch-up re-reads it whole and turn A comes back."""
    from hermes_recall.indexer import Indexer
    from hermes_recall.indexer_reconcile import SecretsUnavailable

    add_session(work, "w1", [msg("user", "quokka question about ferries"), msg("assistant", "quokka answer")])
    Hydrate(monkeypatch, work, fail=1)
    now = time.time()
    ix = Indexer(recall_home)
    try:
        with pytest.raises(SecretsUnavailable):
            ix.index_turn("work", "w1", None, [{"role": "user", "text": "quokka question about ferries", "ts": now}])
        ix.index_turn("work", "w1", None, [{"role": "assistant", "text": "quokka answer", "ts": now + 100}])
        index = ix.index("work")
        assert index.rows("SELECT COUNT(*) FROM chunks WHERE text LIKE '%ferries%'") == [(0,)]

        ix.catch_up()

        assert index.rows("SELECT COUNT(*) FROM chunks WHERE text LIKE '%ferries%'") == [(1,)]
        assert index.rows("SELECT key FROM index_meta WHERE key LIKE 'incomplete:%'") == []  # cleared by the re-read
    finally:
        ix.close()
