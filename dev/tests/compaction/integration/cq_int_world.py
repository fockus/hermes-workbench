"""Shared wiring for the compaction-quality integration scenarios.

The plugin is registered the way Hermes registers it (``register(ctx)``), each agent gets
``clone_for_agent()`` + ``update_model()``, and every tool result passes through the registered
``transform_tool_result`` hook before it enters the history. The fakes are the external
boundaries only: the summary model (``call_llm``) and a private ``HERMES_HOME`` set in-process
whose config routes the flash retry model.
"""
import json
import re

import cq_contract as cq
from cq_eval_world import applied_config  # noqa: F401 -- the gate tests' applied config

from compaction.eval import probes

ROUTED_CONFIG = "auxiliary:\n  goal_judge:\n    provider: opencode-go\n    model: deepseek-v4.1-flash\n"
TEMPLATE_SUMMARY = ("## Goal\nfix the parser\n## Constraints & Preferences\nno new deps\n## Key Decisions\nkeep stock\n"
                    "## Current Work\nediting src/parser.py\n## Next Step\nrun tests/test_parser.py::test_parse first\n")


def private_home(monkeypatch, tmp_path, config=ROUTED_CONFIG):
    home = tmp_path / "hermes"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(config)
    monkeypatch.setenv("HERMES_HOME", str(home))
    return home


class Session:
    """A history built through the registered spill hook, as Hermes's tool executor builds it."""

    def __init__(self, ctx, session_id="int-s1"):
        (self.spill,) = ctx.hooks["transform_tool_result"]
        self.session_id, self.messages, self._n = session_id, [{"role": "system", "content": "sys"}], 0

    def user(self, text):
        self.messages.append({"role": "user", "content": text})

    def assistant(self, text):
        self.messages.append({"role": "assistant", "content": text})

    def tool(self, name, args, result):
        self._n += 1
        cid = "call-%d" % self._n
        self.messages.append(cq.tool_call(cid, name, args))
        replaced = self.spill(result=result, session_id=self.session_id, tool_call_id=cid, tool_name=name)
        self.messages.append(cq.tool_result(cid, replaced if replaced is not None else result))
        return cid


def agent_engine(ctx, session_id="int-s1", window=272_000):
    (engine,) = ctx.engines
    clone = engine.clone_for_agent()
    clone.update_model(model="main-model", context_length=window)
    clone.bind_session_state(session_db=None, session_id=session_id)  # as agent_init binds it
    return clone


def section(text, heading):
    match = re.search(r"^" + re.escape(heading) + r"[^\n]*\n(.*?)(?=^## |\Z)", text or "", re.M | re.S)
    return match.group(1) if match else ""


def summary_text(messages):
    """The compaction summary row of a compacted history ('' when none)."""
    return next((str(m["content"]) for m in messages if "## File Index" in str(m.get("content"))
                 or "## Tool Journal" in str(m.get("content"))), "")


def ok_json(**fields):
    return json.dumps({"success": True, **fields})


def gate_model(regress_ours, only=""):
    """Summaries, probe answers and judge verdicts; with ``regress_ours`` the engine's contexts answer wrong
    (only those holding ``only``: ``"port module 3"`` loses one session)."""
    def respond(n, kwargs):
        prompt = cq.prompt_text(kwargs)
        if kwargs.get("task") == "compression":
            return cq.llm_response(TEMPLATE_SUMMARY)
        if "JSON" in prompt:
            wrong = regress_ours and "## File Index" in prompt and only in prompt
            return cq.llm_response(json.dumps({c: "unknown" if wrong else "port the module" for c in probes.CATEGORIES}))
        return cq.llm_response("NO" if "Candidate answer: unknown" in prompt else "YES")
    return respond


