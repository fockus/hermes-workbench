"""Task 8: the process limiter with its kanban.db queue (REQ-016) and the settings doctor/setup
(REQ-017), on a temporary HERMES_HOME (conftest) with the stock kanban.db and config writers."""

import argparse
import contextlib
import io
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import yaml
from sa_fakes import temp_kanban


@pytest.fixture
def limiter(hermes):
    from subagents.kanban_store import KanbanStore
    from subagents.limiter import Limiter

    return Limiter(KanbanStore())


def _queued_rows():
    conn, _ = temp_kanban()
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'subagents_queue'").fetchone():
            return []
        return [tuple(r) for r in conn.execute(
            "SELECT agent_id, provider, root_task FROM subagents_queue ORDER BY rowid")]
    finally:
        conn.close()


# ── REQ-016: the limiter ────────────────────────────────────────────────────


def test_limiter_thirty_concurrent_requests_never_exceed_eight_or_four_per_provider(limiter):
    providers = ("anthropic", "openai", "opencode-go")
    agents = {"a%02d" % i: providers[i % 3] for i in range(30)}
    lock, running, peak = threading.Lock(), set(), []

    def request(agent):
        state = limiter.acquire(agent, provider=agents[agent], root_task="root-1")
        with lock:
            if state == "running":
                running.add(agent)
            peak.append(len(running))
        return state

    with ThreadPoolExecutor(max_workers=30) as pool:
        states = list(pool.map(request, agents))

    assert states.count("running") == 8 and states.count("queued") == 22
    assert len(_queued_rows()) == 22
    ran = set(running)
    while running:
        per = {p: sum(agents[a] == p for a in running) for p in providers}
        assert len(running) <= 8 and max(per.values()) <= 4
        started = limiter.release(sorted(running)[0])
        running.discard(sorted(running)[0])
        running.update(started)
        ran.update(started)
    assert ran == set(agents)
    assert _queued_rows() == []


def test_limiter_starts_queued_launches_in_order_when_their_provider_has_room(limiter):
    for i in range(4):
        assert limiter.acquire("a%d" % i, provider="anthropic", root_task="r") == "running"
        assert limiter.acquire("o%d" % i, provider="openai", root_task="r") == "running"
    for agent, provider in (("q1", "anthropic"), ("q2", "openai"), ("q3", "anthropic")):
        assert limiter.acquire(agent, provider=provider, root_task="r") == "queued"
    assert [r[0] for r in _queued_rows()] == ["q1", "q2", "q3"]

    assert limiter.release("o0") == ["q2"]   # q1 waits for an anthropic slot; q2 fits
    assert limiter.release("a0") == ["q1"]
    assert limiter.release("a1") == ["q3"]
    assert _queued_rows() == []


def test_limiter_release_of_a_queued_launch_drops_it_from_the_queue(limiter):
    for i in range(8):
        limiter.acquire("a%d" % i, provider="p%d" % (i % 2), root_task="r")
    assert limiter.acquire("late", provider="p0", root_task="r") == "queued"
    assert limiter.release("late") == []
    assert _queued_rows() == []
    assert limiter.release("a0") == []


def test_limiter_refuses_the_1001st_agent_of_one_root_task(limiter):
    for n in range(1000):
        assert limiter.acquire("big-%d" % n, provider="openai", root_task="root-big") == "running"
        limiter.release("big-%d" % n)
    assert limiter.acquire("big-1000", provider="openai", root_task="root-big") == "refused"
    assert limiter.acquire("other", provider="openai", root_task="root-2") == "running"


def test_get_limiter_is_one_limiter_for_the_whole_process(hermes):
    from subagents.limiter import get_limiter

    assert get_limiter() is get_limiter()


def test_limiter_defers_queue_rows_written_from_a_delegate_child_to_the_main_side(limiter):
    from agent.delegation_context import delegated_child_context

    for i in range(8):
        limiter.acquire("a%d" % i, provider="p%d" % (i % 2), root_task="r")
    with delegated_child_context("child-1"):
        assert limiter.acquire("grandchild", provider="p0", root_task="r") == "queued"
    assert _queued_rows() == []
    limiter.store.flush()
    assert _queued_rows() == [("grandchild", "p0", "r")]


# ── REQ-017: doctor and setup ───────────────────────────────────────────────


def _cli(argv, answer=""):
    from subagents import doctor

    parser = argparse.ArgumentParser(prog="hermes")
    node = parser.add_subparsers(dest="command").add_parser("subagents")
    doctor.setup_parser(node)
    node.set_defaults(func=doctor.handle)
    args = parser.parse_args(["subagents", *argv])
    out, old = io.StringIO(), sys.stdin
    sys.stdin = io.StringIO(answer)
    try:
        with contextlib.redirect_stdout(out):
            args.func(args)
    finally:
        sys.stdin = old
    return out.getvalue()


@pytest.fixture
def config(isolated_home, hermes, monkeypatch):
    """config.yaml without delegation settings; installed providers = the fake registry below."""
    import providers

    installed = {"claude-subscription-directsdk-experimental", "openai-codex", "opencode-go"}
    monkeypatch.setattr(providers, "list_providers", lambda: [SimpleNamespace(name=n) for n in sorted(installed)])
    monkeypatch.setattr(providers, "get_provider_profile",
                        lambda name: SimpleNamespace(name=name) if name in installed else None)
    path = isolated_home / "config.yaml"
    path.write_text("# my settings\nmodel:\n  default: some-model\n", encoding="utf-8")
    return path


def test_doctor_reports_missing_delegation_backend_and_depth_without_writing(config):
    before = config.read_bytes()
    report = _cli(["doctor"])
    assert "delegation.backend: subagents" in report and "delegation.max_spawn_depth: 5" in report
    assert "not set" in report and "hermes subagents setup" in report
    assert config.read_bytes() == before


def test_doctor_flags_an_alias_on_a_provider_that_is_not_installed_and_prints_the_remap(config):
    report = _cli(["doctor"])
    assert "opus" in report and "claude-subscription-directsdk is not installed" in report
    snippet = report[report.index("delegation:"):]
    remap = yaml.safe_load(snippet)["delegation"]["backends"]["subagents"]["aliases"]
    assert remap["opus"] == {"provider": "claude-subscription-directsdk-experimental", "model": "opus"}
    assert set(remap) == {"opus", "sonnet", "haiku"}


def test_doctor_is_clean_when_settings_and_providers_are_in_place(config):
    config.write_text(
        "delegation:\n  backend: subagents\n  max_spawn_depth: 5\n  backends:\n    subagents:\n      aliases:\n"
        "        opus: {provider: claude-subscription-directsdk-experimental, model: opus}\n"
        "        sonnet: {provider: claude-subscription-directsdk-experimental, model: sonnet}\n"
        "        haiku: {provider: claude-subscription-directsdk-experimental, model: haiku}\n",
        encoding="utf-8")
    report = _cli(["doctor"])
    assert "not set" not in report and "not installed" not in report and "all set" in report


def test_setup_without_consent_writes_nothing(config):
    before = config.read_bytes()
    _cli(["setup"], answer="n\nn\n")
    _cli(["setup"], answer="")
    assert config.read_bytes() == before


def test_setup_with_consent_writes_the_values_and_keeps_the_rest(config):
    _cli(["setup"], answer="y\nn\n")
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    assert data["delegation"]["backend"] == "subagents" and data["delegation"]["max_spawn_depth"] == 5
    assert "backends" not in data["delegation"]
    assert data["model"]["default"] == "some-model" and "# my settings" in config.read_text(encoding="utf-8")


def test_setup_writes_the_alias_remap_only_after_its_own_consent(config):
    _cli(["setup"], answer="n\ny\n")
    delegation = yaml.safe_load(config.read_text(encoding="utf-8"))["delegation"]
    assert "backend" not in delegation
    assert delegation["backends"]["subagents"]["aliases"]["haiku"] == {
        "provider": "claude-subscription-directsdk-experimental", "model": "haiku"}
    assert "not installed" not in _cli(["doctor"])


def test_a_launch_of_unknown_provider_fits_only_where_any_provider_would(limiter):
    """Astra review round 2 (launch.py:99): a continue after a restart or a profile route has no known provider;
    it is counted as if on the busiest one, so it can never push a real provider past its cap."""
    for n in range(4):
        assert limiter.acquire("busy-%d" % n, provider="anthropic") == "running"

    assert limiter.acquire("unknown", provider=None, wait=False) == "full"
    assert limiter.preview(None) == "queued"
    assert limiter.acquire("other", provider="openai", wait=False) == "running"


def test_a_promoted_launchs_queue_row_leaves_the_board_it_was_queued_on(limiter, monkeypatch, tmp_path):
    """Astra review round 2 (limiter.py:93): a release made while another board is current still clears the row."""
    import sqlite3

    one, two = tmp_path / "one.db", tmp_path / "two.db"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(one))
    for n in range(8):
        limiter.acquire("busy-%d" % n, provider="p-%d" % n)
    assert limiter.acquire("waiting", provider="p-0") == "queued"
    monkeypatch.setenv("HERMES_KANBAN_DB", str(two))  # the releasing context works on another board

    assert limiter.release("busy-0") == ["waiting"]
    with sqlite3.connect(one) as conn:
        assert conn.execute("SELECT agent_id FROM subagents_queue").fetchall() == []
