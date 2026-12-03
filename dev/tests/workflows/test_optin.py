"""Opt-in, size approval and saved-workflow lookup (Task 7: REQ-004, 005, 006, 016, 018)."""

import re
import shutil
from pathlib import Path

import pytest

from workflows import optin, saved

PROBE = Path(__file__).parent / "fixtures" / "saved" / "probe.js"
TEMPLATES = Path(__file__).resolve().parents[2] / "workflows" / "templates"
ESTIMATE = re.compile(r"\d[\d,.]*\s*[kKmM]?\s*tokens?\b", re.I)


def test_tool_description_states_every_opt_in():
    text = optin.TOOL_DESCRIPTION.lower()
    for needle in ("explicit", "workflow", "command", "cli", "cron", "ultracode"):
        assert needle in text
    assert "\n" not in optin.TOOL_DESCRIPTION.strip()


def test_plain_question_not_allowed_and_refusal_is_one_line_with_cost():
    gate = optin.OptIn()
    gate.pre_llm_call(session_id="s", user_message="what is the capital of France?")
    assert not gate.allowed("s", "user")
    line = optin.refusal(3, optin.estimate(3))
    assert "\n" not in line and "3 agents" in line and ESTIMATE.search(line)


@pytest.mark.parametrize("message", ["use a workflow to review this", "сделай через воркфлоу",
                                     "Ворк-флоу, пожалуйста", "usa un flujo de trabajo", "用工作流检查",
                                     "WORKFLOW please", "/review-changes"])
def test_opt_in_turn_allows_a_tool_run(message):
    gate = optin.OptIn()
    gate.pre_llm_call(session_id="s", user_message=message)
    assert gate.allowed("s", "user")


def test_a_file_path_is_not_a_saved_workflow_command():
    gate = optin.OptIn()
    gate.pre_llm_call(session_id="s", user_message="what is in /usr/bin/env?")
    assert not gate.allowed("s", "user")


def test_opt_in_does_not_carry_over_to_the_next_plain_turn():
    gate = optin.OptIn()
    gate.pre_llm_call(session_id="s", user_message="use a workflow")
    gate.pre_llm_call(session_id="s", user_message="thanks, what time is it?")
    assert not gate.allowed("s", "user")


def test_opt_in_is_per_session():
    gate = optin.OptIn()
    gate.pre_llm_call(session_id="a", user_message="run the workflow")
    assert gate.allowed("a", "user") and not gate.allowed("b", "user")


def test_multimodal_turn_reads_text_parts_and_image_only_turn_resets():
    gate = optin.OptIn()
    gate.pre_llm_call(session_id="s", user_message=[{"type": "text", "text": "use a workflow"},
                                                    {"type": "image_url", "image_url": {"url": "x"}}])
    assert gate.allowed("s", "user")
    gate.pre_llm_call(session_id="s", user_message=[{"type": "image_url", "image_url": {"url": "x"}}])
    assert not gate.allowed("s", "user")


@pytest.mark.parametrize("message", ["Explain MyWorkflowFactory", "rename WorkflowEngine", "see myworkflow.py"])
def test_workflow_inside_an_identifier_is_not_an_opt_in(message):
    gate = optin.OptIn()
    gate.pre_llm_call(session_id="s", user_message=message)
    assert not gate.allowed("s", "user")


@pytest.mark.parametrize("message", ["run these workflows", "запусти воркфлоу.", "请用工作流处理"])
def test_whole_word_and_cjk_forms_still_opt_in(message):
    gate = optin.OptIn()
    gate.pre_llm_call(session_id="s", user_message=message)
    assert gate.allowed("s", "user")


@pytest.mark.parametrize("entry", ["command", "cli", "cron", "socket", "ultracode"])
def test_non_model_entries_allowed_without_a_turn(entry):
    assert optin.OptIn().allowed("none", entry)


def test_over_guideline_tool_call_needs_approval_then_runs_when_approved():
    tokens = optin.estimate(12)
    assert optin.size_check(12, tokens, entry="user", approved=False) == "approval_needed"
    text = optin.approval_text(12, tokens)
    assert text.startswith("approval needed: 12 agents, ~") and ESTIMATE.search(text)
    assert optin.size_check(12, tokens, entry="user", approved=True) == "run"
    assert optin.size_check(3, optin.estimate(3), entry="user", approved=False) == "run"
    assert optin.size_check(optin.GUIDELINE, 0, entry="user", approved=False) == "run"


def test_estimate_is_100k_tokens_per_agent_call():  # AGR-074
    assert optin.TOKENS_PER_AGENT == 100_000
    assert optin.estimate(12) == 1_200_000 and optin.estimate(0) == 0


def test_command_run_asks_once_and_unanswered_headless_runs_are_cut():
    asked = []

    def ask(question, choices):
        asked.append((question, choices))
        return "yes"

    assert optin.size_check(12, optin.estimate(12), entry="command", approved=False, ask_choice=ask) == "run"
    assert len(asked) == 1 and "12" in asked[0][0]
    assert optin.size_check(12, 1, entry="command", approved=False, ask_choice=lambda q, c: None) == "cut"
    assert optin.size_check(12, 1, entry="command", approved=False, ask_choice=lambda q, c: "no") == "cut"
    assert optin.size_check(12, 1, entry="cron", approved=False) == "cut"
    assert optin.size_check(12, 1, entry="socket", approved=False) == "cut"


@pytest.fixture
def places(tmp_path, wf_home):
    cwd = tmp_path / "project"
    home = wf_home.parent
    return cwd, [cwd / ".hermes" / "workflows", cwd / ".agents" / "workflows", cwd / ".claude" / "workflows",
                 wf_home / "workflows", home / ".claude" / "workflows", TEMPLATES]


def _place(folder: Path, name: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    return Path(shutil.copy(PROBE, folder / ("%s.js" % name)))


def test_dirs_order_uses_environment(places):
    cwd, want = places
    assert saved.dirs(cwd) == want


def test_project_copy_wins_over_hermes_home(places):
    cwd, dirs = places
    project = _place(dirs[2], "probe")
    _place(dirs[3], "probe")
    assert saved.find("probe", cwd) == project
    out = saved.source("probe", cwd)
    assert out == {"ok": True, "script": PROBE.read_text(encoding="utf-8")}


def test_lookup_walks_all_six_places_in_order(places):
    cwd, dirs = places
    copies = [_place(d, "chain") for d in dirs[:5]]
    for copy in copies:
        assert saved.find("chain", cwd) == copy
        copy.unlink()
    assert saved.find("chain", cwd) == TEMPLATES / "chain.js"


def test_names_lists_each_saved_workflow_once(places):
    cwd, dirs = places
    _place(dirs[0], "probe")
    _place(dirs[4], "probe")
    _place(dirs[3], "chain")
    (dirs[3] / "runs").mkdir()
    names = saved.names(cwd)
    assert names.count("probe") == 1 and names.count("chain") == 1 and "runs" not in names
    assert names == sorted(names)


@pytest.mark.parametrize("name", ["../x", "a/b", "", ".hidden", "..", "x\\y"])
def test_unsafe_names_never_resolve(places, name):
    cwd, dirs = places
    _place(dirs[0], "x")
    assert saved.find(name, cwd) is None


def test_missing_workflow_source_message(places):
    cwd, _ = places
    assert saved.source("nope", cwd) == {"ok": False, "message": "no saved workflow named nope"}


def test_a_directory_named_like_a_workflow_is_skipped(places):
    cwd, dirs = places
    (dirs[0] / "probe.js").mkdir(parents=True)
    later = _place(dirs[1], "probe")
    assert saved.find("probe", cwd) == later


@pytest.mark.skipif(not hasattr(__import__("os"), "geteuid") or __import__("os").geteuid() == 0,
                    reason="root reads any file")
def test_unreadable_or_non_utf8_source_returns_the_load_answer(places):
    cwd, dirs = places
    bad = _place(dirs[0], "latin")
    bad.write_bytes(b"agent('caf\xe9')")
    out = saved.source("latin", cwd)
    assert out["ok"] is False and "latin" in out["message"] and "UTF-8" in out["message"]
    locked = _place(dirs[0], "locked")
    locked.chmod(0)
    try:
        out = saved.source("locked", cwd)
    finally:
        locked.chmod(0o644)
    assert out["ok"] is False and "locked" in out["message"]
