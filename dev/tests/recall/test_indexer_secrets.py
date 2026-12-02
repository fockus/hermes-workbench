"""hermes-recall indexer secret hydration (I-054 part 1): a profile whose stock secret sources failed to
hydrate is never indexed in that pass and is retried on the next one. Real Indexer/Engine, a stock
state.db, a stock ``command`` secret source; only the stock hydrate function (an external boundary) is
replaced where a test needs it to fail."""

import time

import pytest
from rc_world import add_session, msg, write

SECRET = "zq8Hx7mPv2Lr9TwKc4Nd"  # opaque: no vendor prefix, so only the profile's registry knows it


def _stock_work(recall_home, command):
    """Profile ``work`` with a stock ``command`` secret source and nothing registered for it yet."""
    from agent.redact_secret_sources import publish_secret_source_values
    from hermes_cli.env_loader import reset_secret_source_cache

    work = recall_home / "profiles" / "work"
    write(work / "config.yaml", "secrets:\n  command:\n    enabled: true\n    command: \"%s\"\n" % command)
    reset_secret_source_cache(work)
    publish_secret_source_values(work, {})
    return work


@pytest.fixture
def work(recall_home):
    from agent.redact_secret_sources import publish_secret_source_values
    from hermes_cli.env_loader import reset_secret_source_cache

    home = _stock_work(recall_home, "printf 'WORK_API_TOKEN=%s\\\\n'" % SECRET)
    write(home / ".memory-bank" / "notes" / "deploy.md", "# Deploy\nthe token is %s here\n" % SECRET)
    yield home
    reset_secret_source_cache(home)
    publish_secret_source_values(home, {})


class Hydrate:
    """The stock hydrate function, failing for the first ``fail`` calls on the profile's home, then real."""

    def __init__(self, monkeypatch, home, fail=1):
        from hermes_cli import env_loader

        self.real, self.home, self.fail, self.calls = env_loader.hydrate_profile_secret_sources, str(home), fail, []
        monkeypatch.setattr(env_loader, "hydrate_profile_secret_sources", self)

    def __call__(self, home):
        self.calls.append(str(home))
        if str(home) == self.home and self.calls.count(self.home) <= self.fail:
            raise RuntimeError("secret source is down")
        return self.real(home)


def _chunks(index):
    return index.rows("SELECT COUNT(*) FROM chunks")[0][0]


def _index_bytes(ix, name):
    path = ix.index(name).path
    ix.close()  # checkpoints the WAL into the main file
    return b"".join(p.read_bytes() for p in (path, path.with_name(path.name + "-wal")) if p.exists())


def test_owner_scope_hydrate_fails_nothing_indexed_and_error_recorded(recall_home, work, monkeypatch):
    from hermes_recall.server_engine import Engine

    Hydrate(monkeypatch, work, fail=99)
    engine = Engine(recall_home)
    try:
        assert engine.ready.wait(10)
        status = {entry["profile"]: entry for entry in engine.status()["indexes"]}

        assert status["work"]["chunks"] == 0
        assert "SecretsUnavailable" in status["work"]["last_error"] and "work" in status["work"]["last_error"]
        assert status["default"]["last_error"] is None
    finally:
        engine.close()


def test_owner_scope_hydrate_fails_then_succeeds_secret_redacted(recall_home, work, monkeypatch):
    from hermes_recall.indexer import Indexer
    from hermes_recall.indexer_reconcile import SecretsUnavailable

    hydrate = Hydrate(monkeypatch, work, fail=1)
    ix = Indexer(recall_home)
    try:
        with pytest.raises(SecretsUnavailable):
            ix.reconcile("work")
        assert _chunks(ix.index("work")) == 0

        ix.reconcile("work")  # the next pass asks the stock function again

        index = ix.index("work")
        assert _chunks(index) > 0 and hydrate.calls.count(str(work)) == 2
        assert index.rows("SELECT COUNT(*) FROM chunks WHERE text LIKE ? OR header LIKE ?",
                          ("%" + SECRET + "%",) * 2) == [(0,)]
        assert not index.fts(SECRET)
    finally:
        raw = _index_bytes(ix, "work")
    assert SECRET.encode() not in raw


def test_owner_scope_hydrate_success_called_once_per_home(recall_home, monkeypatch):
    from hermes_cli import env_loader
    from hermes_recall.indexer import Indexer

    calls = []
    monkeypatch.setattr(env_loader, "hydrate_profile_secret_sources", lambda home: calls.append(str(home)) or {})
    write(recall_home / ".memory-bank" / "notes" / "a.md", "# A\nalpha\n")
    ix = Indexer(recall_home)
    try:
        ix.reconcile("default")
        ix.reconcile("default")
        ix.index_turn("default", "s1", None, [{"role": "user", "text": "hello", "ts": time.time()}])
        assert calls == [str(recall_home)]
    finally:
        ix.close()


def test_catch_up_one_profile_failing_hydrate_other_profiles_indexed(recall_home, work, monkeypatch):
    from hermes_recall.indexer import Indexer

    add_session(recall_home, "s1", [msg("user", "wombat question"), msg("assistant", "wombat answer")])
    add_session(work, "w1", [msg("user", "quokka question"), msg("assistant", "quokka answer")])
    Hydrate(monkeypatch, work, fail=1)
    ix = Indexer(recall_home)
    try:
        report = ix.catch_up()

        assert ix.index("default").fts("wombat") and _chunks(ix.index("work")) == 0
        assert list(report.errors) == ["work"] and "SecretsUnavailable" in report.errors["work"]

        report = ix.catch_up()  # retried on the next pass: no sleep, no backoff

        assert not report.errors and ix.index("work").fts("quokka")
    finally:
        ix.close()


def test_turn_and_summary_for_a_failing_profile_are_not_indexed_then_retried(recall_home, work, monkeypatch):
    from hermes_recall.indexer import Indexer
    from hermes_recall.indexer_reconcile import SecretsUnavailable

    Hydrate(monkeypatch, work, fail=2)
    ix = Indexer(recall_home)
    turn = [{"role": "user", "text": "key %s here" % SECRET, "ts": time.time()}]
    try:
        with pytest.raises(SecretsUnavailable):
            ix.index_turn("work", "s1", None, turn)
        with pytest.raises(SecretsUnavailable):
            ix.index_summary("work", "s1", "summary %s" % SECRET, "compaction")
        assert _chunks(ix.index("work")) == 0

        assert ix.index_turn("work", "s1", None, turn) == 1
        assert not ix.index("work").fts(SECRET)
    finally:
        ix.close()


def test_owner_scope_source_failing_inside_stock_is_a_failure_and_retried(recall_home):
    """Stock swallows a failed source: it returns {} and leaves the home unmarked. That is a failure here."""
    from hermes_recall.indexer import Indexer
    from hermes_recall.indexer_reconcile import SecretsUnavailable
    from agent.redact_secret_sources import publish_secret_source_values
    from hermes_cli.env_loader import reset_secret_source_cache

    home = _stock_work(recall_home, "exit 1")
    write(home / ".memory-bank" / "notes" / "n.md", "# N\nsome note\n")
    ix = Indexer(recall_home)
    try:
        for _ in range(2):  # not memoised: it fails again, it is asked again
            with pytest.raises(SecretsUnavailable):
                ix.reconcile("work")
        assert _chunks(ix.index("work")) == 0 and not ix.hydrated

        write(home / "config.yaml", "secrets:\n  command:\n    enabled: false\n")  # source removed: nothing to apply
        reset_secret_source_cache(home)
        ix.reconcile("work")

        assert _chunks(ix.index("work")) > 0
    finally:
        ix.close()
        reset_secret_source_cache(home)
        publish_secret_source_values(home, {})

