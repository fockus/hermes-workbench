"""Synthetic sessions (AGR-046): what the generator and the gate refuse, and the user's ``state.db`` never opened.

Every refusal happens before any agent or model call. Every test is offline. ``HERMES_HOME`` is a private
temp home (conftest), so its ``state.db`` stands for the user's real one.
"""
import os
from pathlib import Path

import cq_synth_world
import pytest
from cq_eval_world import applied_config
from cq_synth_world import FakeAgent, generate_main, real_state_db

from compaction.eval import run, synth

# fixtures, bound by assignment so pytest collects them (the autouse offline guard included)
nothing_leaves_the_machine, opened = cq_synth_world.nothing_leaves_the_machine, cq_synth_world.opened


@pytest.mark.parametrize("which", ["state.db", "existing"])
def test_the_real_state_db_or_an_existing_file_is_refused_before_any_agent(tmp_path, which, capsys):
    made = []
    target = real_state_db() if which == "state.db" else tmp_path / "old.db"
    if which == "existing":
        target.write_text("")

    code = synth.main(["generate", "--db", str(target)], config=applied_config(), route={"model": "fake"},
                      make_agent=lambda options: FakeAgent(options, made))

    assert code == 2 and made == [] and "refused" in capsys.readouterr().err
    assert which == "existing" or not real_state_db().exists()


def test_an_unapproved_main_route_is_refused_before_any_agent(tmp_path, capsys):
    config, made = applied_config(), []
    config["model"]["default"] = "some-other-model"

    code, db = generate_main(tmp_path, made, config=config)

    assert code == 2 and made == [] and not db.exists() and "no model was called" in capsys.readouterr().err


@pytest.mark.parametrize("extra", [["--sessions", "11"], ["--sessions", "13"], ["--max-iterations", "31"],
                                   ["--max-calls", "0"]])
def test_out_of_bounds_options_are_refused(tmp_path, extra):
    made = []

    with pytest.raises(SystemExit) as exit_:
        generate_main(tmp_path, made, *extra)

    assert exit_.value.code == 2 and made == []


def test_an_agent_that_opens_the_default_session_db_is_refused(tmp_path):
    from hermes_state import SessionDB

    def open_default():
        with pytest.raises(PermissionError, match="state.db is not opened"):
            SessionDB()

    code, _ = generate_main(tmp_path, [], check=open_default)

    assert code == 0 and not real_state_db().exists()


@pytest.mark.parametrize("argv", [["gate", "--sessions", "10", "--tasks", "0"],
                                  ["gate", "--db", "LIVE", "--sessions", "10", "--tasks", "0"]])
def test_the_gate_without_db_or_on_the_hermes_state_db_is_refused_before_any_model_call(argv, opened, monkeypatch):
    """Astra SG r1 #2 (AGR-046): the gate never falls back to, nor accepts, the user's ``state.db``."""
    real_state_db().write_text("")
    argv = [str(real_state_db()) if a == "LIVE" else a for a in argv]
    monkeypatch.setattr(run, "LiveModel", lambda *a, **k: pytest.fail("a model was called"))

    with pytest.raises(SystemExit) as exit_:
        sys_exit = run.main(argv, config=applied_config())
        raise SystemExit(sys_exit)

    assert exit_.value.code == 2
    assert all(Path(p).resolve() != real_state_db().resolve() for p in opened), "state.db was opened"


def test_a_codex_app_server_main_route_is_refused(monkeypatch):
    """Astra SG r1 #4: a codex subprocess turn reports one api call and bypasses the egress tripwire."""
    import hermes_cli.config
    import hermes_cli.runtime_provider

    monkeypatch.setattr(hermes_cli.config, "load_config_readonly", lambda: {"model": {"default": "gpt-x"}})
    monkeypatch.setattr(hermes_cli.runtime_provider, "resolve_runtime_provider", lambda **kw: {
        "provider": "openai-codex", "base_url": "https://example.invalid/v1", "api_mode": "codex_app_server"})

    with pytest.raises(ValueError, match="codex_app_server"):
        run.live.cli_route()


@pytest.mark.parametrize("where", ["hermes", ".claude", ".codex"])
def test_a_db_under_a_live_profile_is_refused(where, tmp_path, monkeypatch):
    """Astra SG r1 #5: no synthetic database (nor its parent directory) under ~/.hermes, ~/.claude, ~/.codex."""
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    base = Path(os.environ["HERMES_HOME"]) if where == "hermes" else home / where
    target = base / "new" / "synthetic.db"

    assert synth.refusal(target) and not target.parent.exists()


def test_a_db_under_the_live_profile_spelled_in_another_case_is_refused(tmp_path, monkeypatch):
    """Astra SG r2 #2: ``~/.Hermes/new/s.db`` is under ``~/.hermes`` on a case-insensitive volume; nothing is created."""
    home = tmp_path / "hh"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    if not Path(str(tmp_path).upper()).exists():
        pytest.skip("the temp filesystem is case-sensitive")

    assert synth.refusal(tmp_path / "HH" / "new" / "s.db") is not None
    assert list(home.iterdir()) == []
