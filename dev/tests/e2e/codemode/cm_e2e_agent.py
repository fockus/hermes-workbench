"""A real Hermes agent turn whose model is scripted (the one external boundary of the e2e tests): the stock
``AIAgent`` with its model client, the model-metadata fetch and the Hermes home replaced; every
tool call the scripted model makes runs through the agent's own tool loop."""

from __future__ import annotations

import itertools
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

_IDS = itertools.count(1)


def code(script: str) -> list:
    """One model response holding one codemode call."""
    return [SimpleNamespace(id="cm-e2e-%d" % next(_IDS), type="function",
                            function=SimpleNamespace(name="codemode", arguments=json.dumps({"code": script})))]


def _response(tool_calls=None, content: str = "") -> Any:
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    finish = "tool_calls" if tool_calls else "stop"
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish)], model="m", usage=None)


def agent(home: Path, toolsets: list[str], session_id: str | None = None) -> Any:
    from run_agent import AIAgent

    (home / "logs").mkdir(parents=True, exist_ok=True)
    with patch("run_agent._hermes_home", home), patch("agent.model_metadata.fetch_model_metadata", return_value={}):
        made = AIAgent(api_key="k", base_url="https://openrouter.ai/api/v1", quiet_mode=True, skip_context_files=True,
                       skip_memory=True, enabled_toolsets=toolsets, session_id=session_id)
    made.compression_enabled = made.save_trajectories = False
    return made


def script_model(made: Any, steps: list[list], answer: str = "done") -> None:
    """The agent's model makes each step's calls, then answers ``answer``."""
    made.client = MagicMock()
    made.client.chat.completions.create.side_effect = [_response(s) for s in steps] + [_response(content=answer)]


def turn(made: Any, steps: list[list]) -> list[dict]:
    """One turn of the scripted model; returns the codemode results of the turn (the JSON object each tool
    message starts with: stock appends its tool-loop warning after a third failure in one turn)."""
    script_model(made, steps)
    out = made.run_conversation("go")
    decode = json.JSONDecoder().raw_decode
    return [decode(m["content"])[0] for m in out["messages"] if m.get("role") == "tool"]
