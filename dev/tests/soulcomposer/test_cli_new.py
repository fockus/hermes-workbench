"""``hermes soul new`` clones the MAIN profile, not the active one (AGR-080, AGR-092).

Stock ``hermes profile create --clone`` copies the ACTIVE profile; ``--clone-from <profile>`` names the source
("default" is the main profile ~/.hermes). The fake ``hermes`` of test_cli logs its argv."""

from __future__ import annotations

from sc_fakes import profile
from test_cli import _calls, _run, _tree, store  # noqa: F401  (the fixture is used by name)


def test_new_under_an_active_profile_clones_the_main_profile(sc_home, store, capsys, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("HERMES_HOME", str(profile(sc_home, "coder")))

    rc, out = _run(capsys, "new", "reviewer", "--role", "reviewer")

    assert rc == 0, out
    assert _calls(tmp_path) == [["profile", "create", "reviewer", "--clone-from", "default"]]


def test_new_clone_from_names_another_source(sc_home, store, capsys, tmp_path):  # noqa: F811
    profile(sc_home, "coder")

    rc, out = _run(capsys, "new", "reviewer", "--role", "reviewer", "--clone-from", "coder")

    assert rc == 0, out
    assert _calls(tmp_path) == [["profile", "create", "reviewer", "--clone-from", "coder"]]


def test_new_clone_from_an_unknown_profile_is_refused_writing_nothing(sc_home, store, capsys, tmp_path):  # noqa: F811
    before = _tree(sc_home)

    rc, out = _run(capsys, "new", "reviewer", "--role", "reviewer", "--clone-from", "ghost")

    assert rc == 1 and "ghost" in out and "nothing written" in out
    assert _calls(tmp_path) == [] and _tree(sc_home) == before


def test_new_clone_from_an_invalid_name_is_refused(sc_home, store, capsys, tmp_path):  # noqa: F811
    rc, out = _run(capsys, "new", "reviewer", "--role", "reviewer", "--clone-from", "../x")

    assert rc == 1 and "nothing written" in out and _calls(tmp_path) == []
