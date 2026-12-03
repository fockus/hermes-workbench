"""workflows.agents.HermesAgentHost against its host environment: harness models, a missing hermes-subagents
install, and script loading (spec workflow-engine Task 6: REQ-008, REQ-028). Split from test_agents.py for size."""

import sys

import pytest
from wf_fakes import FakeApi

from workflows.agents import HermesAgentHost

SECRET = "sk-ant-api03-" + "B" * 40


def _host(tmp_path, **kw):
    api = FakeApi(tmp_path / "steps")
    return api, HermesAgentHost(api=api.factory, **kw)


def _req(n=1, prompt="do it", **kw):
    return {"agentId": "wf-run/wf-agent-%d" % n, "index": n, "prompt": prompt, "label": "a%d" % n,
            "agentType": "general-purpose", **kw}


def test_a_codex_model_reaches_the_api_unchanged(tmp_path):
    pytest.importorskip("harnessrunner")
    api, host = _host(tmp_path)

    out = host.spawn(_req(1, "port", model="codex:gpt-5.6-sol", cwd=str(tmp_path)))

    assert out["ok"] is True and api.calls[0]["model"] == "codex:gpt-5.6-sol"
    assert api.cwds == [str(tmp_path)]


def test_a_harness_model_without_harness_runner_fails_naming_it(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "harnessrunner", None)
    api, host = _host(tmp_path)

    out = host.spawn(_req(1, "port", model="codex:gpt-5.6-sol"))

    assert out["ok"] is False and "harness-runner not installed" in out["error"] and api.calls == []


def test_without_hermes_subagents_an_agent_fails_with_the_install_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "subagents.api", None)

    out = HermesAgentHost().spawn(_req(1))

    assert out["ok"] is False and out["error"].startswith("hermes-subagents not installed: ")


def test_load_uses_the_injected_find_and_keeps_script_paths_inside_the_cwd(tmp_path):
    saved = tmp_path / "review.js"
    saved.write_text("SAVED", encoding="utf-8")
    seen: list = []
    host = HermesAgentHost(find=lambda name, cwd: seen.append((name, cwd)) or (saved if name == "review" else None),
                           cwd=str(tmp_path))
    (tmp_path / "local.js").write_text("LOCAL", encoding="utf-8")

    assert host.load({"name": "review"}) == {"ok": True, "script": "SAVED"} and seen[0][0] == "review"
    assert host.load({"scriptPath": "local.js"}) == {"ok": True, "script": "LOCAL"}
    outside = host.load({"scriptPath": str(tmp_path.parent / ("%s.js" % SECRET))})
    assert outside["ok"] is False and outside["message"] and SECRET not in outside["message"]
    assert not (missing := host.load({"name": SECRET}))["ok"] and SECRET not in missing["message"]
    homeless, ran = HermesAgentHost(find=lambda name, cwd: saved), tmp_path / "ran"  # no explicit, no session cwd
    assert homeless.gate("touch %s" % ran)["ok"] is False and not ran.exists()
    assert homeless.load({"name": "review"})["ok"] is False and homeless.load({"scriptPath": "local.js"})["ok"] is False
