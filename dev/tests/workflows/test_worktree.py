"""Worktree isolation of agents (workflow-engine Task 13, REQ-027): workflows/worktree.py ``Isolated`` around any
AgentHost. Real git in a temporary repo, a fake inner host that writes into ``req["cwd"]``."""

import json
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

import pytest
from wf_contract_run import runner_pids, script
from wf_fakes import ScriptedHost

from workflows.engine import WorkflowEngine
from workflows.store import RunStore
from workflows.worktree import Isolated

RUN = "wf-20261101-000000-aaaaaa"


@pytest.fixture(autouse=True)
def no_runner_left():
    yield
    deadline = time.monotonic() + 3
    while runner_pids() and time.monotonic() < deadline:
        time.sleep(0.05)
    left = runner_pids()
    for pid in left:
        os.kill(pid, signal.SIGKILL)
    assert not left, "runner processes outlived their run: %s" % left


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    _git(path, "-c", "init.defaultBranch=main", "init", "-q")
    _git(path, "config", "user.email", "t@example.invalid")
    _git(path, "config", "user.name", "t")
    (path / "README").write_text("base\n", encoding="utf-8")
    _git(path, "add", "README")
    _git(path, "commit", "-qm", "base")
    yield path
    assert _git(path, "worktree", "list", "--porcelain").count("worktree ") == 1, "a worktree was left behind"


@pytest.fixture
def run_folder():
    return RunStore().create(RUN, "return 1", {})


class Writer:
    """Writes ``edited.txt`` into its cwd when the prompt says EDIT; ``fail`` answers or raises an error."""

    def __init__(self, fail=None, wait=None):
        self.fail, self.wait, self.cwds = fail, wait, []

    def spawn(self, req):
        self.cwds.append(req["cwd"])
        if self.wait:
            self.wait()
        if "EDIT" in req["prompt"]:
            (Path(req["cwd"]) / "edited.txt").write_text("changed by %s\n" % req["label"], encoding="utf-8")
        if self.fail == "raise":
            raise RuntimeError("agent crashed")
        if self.fail:
            return {"ok": False, "error": "agent failed"}
        return {"ok": True, "text": "done"}


def _req(label, prompt="EDIT it", index=0):
    return {"agentId": "%s/wf-agent-%d" % (RUN, index), "index": index, "prompt": prompt, "label": label,
            "isolation": "worktree", "runId": RUN}


def _branches(repo):
    return [b for b in _git(repo, "branch", "--format=%(refname:short)").split() if b != "main"]


def _reports(folder):
    return [json.loads(line) for line in (folder / "worktrees.jsonl").read_text(encoding="utf-8").splitlines()]


def test_agent_that_edits_a_file_leaves_a_reported_branch(repo, run_folder):
    host = Isolated(Writer(), cwd=repo)

    result = host.spawn(_req("editor"))

    assert result["ok"] and result["branch"] == "wf/%s/editor" % RUN
    assert Path(result["cwd"]) != repo and not Path(result["cwd"]).exists()
    assert _git(repo, "show", "wf/%s/editor:edited.txt" % RUN) == "changed by editor\n"
    assert _reports(run_folder) == [{"label": "editor", "branch": "wf/%s/editor" % RUN, "changed": True}]
    assert (run_folder / "worktrees.jsonl").stat().st_mode & 0o777 == 0o600
    assert _git(repo, "status", "--porcelain") == "" and not (repo / "edited.txt").exists()


def test_agent_that_edits_nothing_leaves_no_worktree_and_no_branch(repo, run_folder):
    result = Isolated(Writer(), cwd=lambda: str(repo)).spawn(_req("reader", prompt="look only"))

    assert result["ok"] and "branch" not in result
    assert _branches(repo) == []
    assert _reports(run_folder) == [{"label": "reader", "branch": None, "changed": False}]


def test_two_parallel_isolated_agents_get_their_own_worktrees(repo, run_folder):
    both = threading.Barrier(2, timeout=20)
    inner = Writer(wait=both.wait)
    host = Isolated(inner, cwd=repo)
    results = {}
    threads = [threading.Thread(target=lambda n=n: results.update({n: host.spawn(_req("same", index=n))}))
               for n in (1, 2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)

    assert len(set(inner.cwds)) == 2
    assert sorted(r["branch"] for r in results.values()) == ["wf/%s/same" % RUN, "wf/%s/same-2" % RUN]
    assert sorted(_branches(repo)) == ["wf/%s/same" % RUN, "wf/%s/same-2" % RUN]


@pytest.mark.parametrize("fail", ["answer", "raise"])
def test_a_failed_agent_still_has_its_worktree_removed(repo, run_folder, fail):
    host = Isolated(Writer(fail=fail), cwd=repo)

    if fail == "raise":
        with pytest.raises(RuntimeError):
            host.spawn(_req("broken"))
    else:
        assert host.spawn(_req("broken"))["ok"] is False

    assert _branches(repo) == ["wf/%s/broken" % RUN]  # the edit is kept whatever the answer
    assert _reports(run_folder)[0]["changed"] is True


def test_isolation_outside_a_git_repo_fails_without_spawning(tmp_path, run_folder):
    plain = tmp_path / "plain"
    plain.mkdir()
    inner = Writer()

    result = Isolated(inner, cwd=plain).spawn(_req("editor"))

    assert result == {"ok": False, "error": "worktree isolation needs a git repository: %s" % plain}
    assert inner.cwds == []


def test_a_label_with_slashes_gives_a_safe_branch_name(repo, run_folder):
    result = Isolated(Writer(), cwd=repo).spawn(_req("fix/../a b:c"))
    empty = Isolated(Writer(), cwd=repo).spawn(_req("///", index=7))

    assert result["branch"] == "wf/%s/fix-.-a-b-c" % RUN
    assert empty["branch"] == "wf/%s/agent-7" % RUN
    _git(repo, "check-ref-format", "refs/heads/" + result["branch"])


def test_other_calls_pass_through_and_resume_of_an_isolated_agent_is_refused(repo, run_folder):
    inner = ScriptedHost()
    host = Isolated(inner, cwd=repo)
    host.spawn({"agentId": "a/plain", "label": "p", "prompt": "x"})
    host.spawn(_req("iso", prompt="look"))

    assert inner.spawns[0] == {"agentId": "a/plain", "label": "p", "prompt": "x"}
    assert host.resume("a/plain", "more") == {"ok": True, "text": "resumed a/plain"}
    assert host.resume(_req("iso")["agentId"], "more") == {
        "ok": False, "error": "resume of a worktree-isolated agent is not supported yet"}
    assert host.gate("true", None) == {"ok": True, "output": ""}
    assert host.load({"name": "none"})["ok"] is False


def test_a_repo_without_identity_commits_as_hermes_workflow(repo, run_folder):
    _git(repo, "config", "--unset", "user.name")
    _git(repo, "config", "--unset", "user.email")

    result = Isolated(Writer(), cwd=repo).spawn(_req("editor"))

    assert _git(repo, "log", "-1", "--format=%an <%ae>", result["branch"]) == "hermes-workflow <workflow@localhost>\n"
    assert "user.name" not in _git(repo, "config", "--list", "--local")


def test_a_repo_without_a_commit_fails_without_spawning(tmp_path, run_folder):
    bare = tmp_path / "fresh"
    bare.mkdir()
    _git(bare, "init", "-q")
    inner = Writer()

    result = Isolated(inner, cwd=bare).spawn(_req("editor"))

    assert result["ok"] is False and result["error"].startswith("worktree isolation failed: ")
    assert inner.cwds == []


def test_default_root_is_beside_the_run_store(repo, run_folder):
    result = Isolated(Writer(), cwd=repo).spawn(_req("editor"))

    assert Path(result["cwd"]).parent == RunStore().root.parent / "worktrees" / RUN


def test_engine_run_with_an_isolated_agent_reports_its_branch(repo):
    def edit(req):
        (Path(req["cwd"]) / "edited.txt").write_text("changed\n", encoding="utf-8")

    engine = WorkflowEngine(host=Isolated(ScriptedHost(on_spawn=edit), cwd=repo))
    summary = engine.run(script("return await agent('EDIT', {label: 'editor', isolation: 'worktree'})"),
                         args=None, budget_tokens=None, entry="user", approved=True)

    assert summary.status == "done", summary.text
    reports = _reports(RunStore().folder(summary.run_id))
    assert reports == [{"label": "editor", "branch": "wf/%s/editor" % summary.run_id, "changed": True}]
    assert _git(repo, "show", "%s:edited.txt" % reports[0]["branch"]) == "changed\n"
    assert _git(repo, "status", "--porcelain") == ""


def test_an_agent_that_commits_its_own_edit_keeps_its_branch(repo, run_folder):
    def commit(req):
        (Path(req["cwd"]) / "edited.txt").write_text("committed\n", encoding="utf-8")
        _git(req["cwd"], "add", "edited.txt")
        _git(req["cwd"], "commit", "-qm", "agent commit")

    result = Isolated(ScriptedHost(on_spawn=commit), cwd=repo).spawn(_req("committer", prompt="look"))

    assert result["branch"] == "wf/%s/committer" % RUN
    assert _git(repo, "show", "wf/%s/committer:edited.txt" % RUN) == "committed\n"
    assert _reports(run_folder)[0]["changed"] is True


def test_a_failed_save_keeps_the_worktree_with_the_edits(repo, run_folder):
    def block_index(req):
        (Path(req["cwd"]) / "edited.txt").write_text("unsaved\n", encoding="utf-8")
        Path(_git(req["cwd"], "rev-parse", "--path-format=absolute", "--git-path", "index.lock").strip()).touch()

    result = Isolated(ScriptedHost(on_spawn=block_index), cwd=repo).spawn(_req("editor", prompt="look"))

    kept = Path(result["cwd"])
    assert (kept / "edited.txt").read_text(encoding="utf-8") == "unsaved\n"
    assert _reports(run_folder)[0]["kept"] == str(kept) and "error" in _reports(run_folder)[0]
    Path(_git(kept, "rev-parse", "--path-format=absolute", "--git-path", "index.lock").strip()).unlink()
    _git(repo, "worktree", "remove", "--force", str(kept))


def test_a_gate_runs_in_the_worktree_before_it_is_removed(repo, run_folder):
    class Gated(Writer):
        def gate(self, command, cwd=None):
            return {"ok": (Path(cwd) / "edited.txt").is_file(), "output": command}

    result = Isolated(Gated(), cwd=repo).spawn({**_req("editor"), "gate": "test -f edited.txt"})

    assert result["gate"] == {"ok": True, "output": "test -f edited.txt"}


def test_a_secret_in_the_label_stays_out_of_branch_report_and_commit(repo, run_folder):
    result = Isolated(Writer(), cwd=repo).spawn(_req("EDIT https://bob:hunter2secret@example.com/x"))

    assert "hunter2secret" not in result["branch"]
    assert "hunter2secret" not in (run_folder / "worktrees.jsonl").read_text(encoding="utf-8")
    assert "hunter2secret" not in _git(repo, "log", "-1", "--format=%B", result["branch"])


def test_linked_worktrees_of_one_repo_share_one_lock(repo, tmp_path):
    from workflows.worktree import _repo_key

    _git(repo, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"), "HEAD")
    try:
        assert _repo_key(str(tmp_path / "side")) == _repo_key(str(repo))
    finally:
        _git(repo, "worktree", "remove", "--force", str(tmp_path / "side"))


def test_a_once_isolated_agent_rerun_without_isolation_resumes(repo, run_folder):
    inner = ScriptedHost()
    host = Isolated(inner, cwd=repo)
    host.spawn(_req("iso", prompt="look"))
    host.spawn({"agentId": _req("iso")["agentId"], "label": "iso", "prompt": "x"})

    assert host.resume(_req("iso")["agentId"], "more")["ok"] is True
