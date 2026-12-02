"""Engine products for the checker unit tests, built on the installed stock ContextCompressor.

``GoodEngine`` meets every engine and summary requirement in the smallest way the stock seams
allow; ``BareEngine`` is a plain stock subclass. ``product(...)`` wires either into a plugin.
"""
import inspect
import json
import logging
import re
import threading
from pathlib import Path
from types import SimpleNamespace

import agent.context_compressor as cc
from agent.context_compressor import ContextCompressor

FLASH = "deepseek-v4.1-flash"
SYNTHETIC = ("[ASYNC DELEGATION BATCH COMPLETE", "[keep-going]")
SPILLED = re.compile(r"\[full output: ([^\]]+)\]")
log = logging.getLogger("cq_fake_engine")


def _real_users(messages):
    return [m for m in messages if m.get("role") == "user" and not str(m.get("content")).startswith(SYNTHETIC)]


def _calls(messages):
    for m in messages:
        for c in m.get("tool_calls") or []:
            yield c["function"]["name"], json.loads(c["function"]["arguments"] or "{}")


def render_sections(turns) -> str:
    calls = list(_calls(turns))
    files = sorted({a["path"] for _, a in calls if "path" in a})
    return "\n\n## File Index\n%s\n\n## Tool Journal\n%s\n\n## User Messages\n%s\n" % (
        "\n".join("- %s" % f for f in files), "\n".join("- %s" % n for n, _ in calls),
        "\n".join(str(m["content"]) for m in _real_users(turns)))


def _tail_lines(text: str) -> str:
    try:
        data = json.loads(text)
    except ValueError:
        return ""
    if isinstance(data, dict) and data.get("error"):
        return "\n".join(str(data.get("output") or data["error"]).splitlines()[-40:])
    return ""


def error_tails(turns) -> str:
    out = []
    for m in turns:
        if m.get("role") != "tool":
            continue
        content, spilled = str(m.get("content")), SPILLED.search(str(m.get("content")))
        if spilled:
            tail = _tail_lines(Path(spilled.group(1)).read_text(encoding="utf-8"))
            if tail:
                out.append("spill: %s\n%s" % (spilled.group(1), tail))
        elif _tail_lines(content):
            out.append(_tail_lines(content))
    return "\n\n".join(out)


class BareEngine(ContextCompressor):
    @property
    def name(self) -> str:
        return "quality"


class GoodEngine(BareEngine):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._cq_args, self._cq_lock, self._cq_tails = (args, kwargs), threading.Lock(), ""

    @property
    def tail_token_budget(self) -> int:
        return 25000

    @tail_token_budget.setter
    def tail_token_budget(self, value) -> None:
        pass

    def clone_for_agent(self):
        return type(self)(*self._cq_args[0], **self._cq_args[1])

    def compress(self, messages, current_tokens=None, focus_topic=None, force=False, memory_context="",
                 bypass_cooldown=False):
        if not self._cq_lock.acquire(blocking=False):
            return list(messages)
        try:
            return super().compress(messages, current_tokens, focus_topic, force, memory_context, bypass_cooldown)
        finally:
            self._cq_lock.release()

    def _call_summary_llm(self, messages, prompt_started_at):
        try:
            return super()._call_summary_llm(messages, prompt_started_at)
        except Exception:
            response = cc.call_llm(task="compression", provider="deepseek", model=FLASH, messages=list(messages))
            return response.choices[0].message.content

    @classmethod
    def _summary_template_sections(cls, _section, summary_budget, _session_log_section):
        return super()._summary_template_sections(_section, summary_budget, _session_log_section) + (
            "\n\n## Current Work\n[What was in progress right before compaction]"
            "\n\n## Next Step\n[The exact place to resume: file, line, command or test]")

    def _generate_summary(self, turns_to_summarize, focus_topic=None, memory_context="", bypass_cooldown=False):
        self._cq_tails = error_tails(turns_to_summarize)
        summary = super()._generate_summary(turns_to_summarize, focus_topic, memory_context, bypass_cooldown)
        return None if summary is None else summary + render_sections(turns_to_summarize)

    def _build_summary_prompt(self, content_to_summarize, summary_budget, focus_topic, memory_context, has_user_turn):
        messages = super()._build_summary_prompt(content_to_summarize, summary_budget, focus_topic, memory_context,
                                                 has_user_turn)
        if self._cq_tails:
            messages[-1] = dict(messages[-1], content=messages[-1]["content"] + "\n\nFAILED TOOLS:\n" + self._cq_tails)
        return messages

    def _build_static_fallback_summary(self, turns_to_summarize, reason=None):
        return super()._build_static_fallback_summary(turns_to_summarize, reason) + render_sections(turns_to_summarize)

    @classmethod
    def _latest_user_task_snapshot(cls, messages):
        return super()._latest_user_task_snapshot(_real_users(messages))


class LockedDefaultClone(GoodEngine):
    clone_for_agent = ContextCompressor.clone_for_agent


SEAMS = [n for n in vars(GoodEngine) if callable(getattr(ContextCompressor, n, None)) and not n.startswith("__")]
BUILT_AGAINST = {n: str(inspect.signature(getattr(ContextCompressor, n))) for n in SEAMS}

APPLIED = {"compression.threshold": 0.75, "compression.threshold_tokens": 200000,
           "compression.codex_gpt55_autoraise": False, "compression.hygiene_hard_message_limit": 5000,
           "compression.prepare_ahead": True, "auxiliary.compression.provider": "openai-codex",
           "auxiliary.compression.model": "gpt-6.2-astra"}


def check_config(config) -> list:
    problems = []
    for dotted, want in APPLIED.items():
        node = config
        for key in dotted.split("."):
            node = node.get(key) if isinstance(node, dict) else None
        if node != want:
            problems.append("%s is %r, expected %r" % (dotted, node, want))
    return problems


def product(engine_cls=GoodEngine, *, cap=200_000, checks_stock=True, check=check_config):
    def register(ctx):
        drift = [n for n, sig in BUILT_AGAINST.items() if str(inspect.signature(getattr(ContextCompressor, n))) != sig]
        if checks_stock and drift:
            log.warning("stock ContextCompressor changed (%s); stock compressor stays", ", ".join(drift))
            return
        ctx.register_context_engine(engine_cls(model="main-model", threshold_percent=0.75,
                                               threshold_tokens_cap=cap, quiet_mode=True))

    engine = SimpleNamespace(QualityCompressor=engine_cls, check_config=check)
    return SimpleNamespace(plugin=SimpleNamespace(register=register), engine=engine)
