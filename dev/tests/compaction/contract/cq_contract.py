"""Shared plumbing for the compaction-quality contract checkers (spec Task 1).

A checker is ``check(p, tmp) -> list[str]``: ``p`` carries the product modules, ``tmp`` is a
private directory, and the list holds every violation of the requirement it observes. The gated
``test_*_contract.py`` files apply checkers to the real product; ``unit/`` applies them to fakes.
"""
import contextlib
import importlib
import importlib.util
import json
import logging
import os
import re
from pathlib import Path
from types import SimpleNamespace

REPO = Path(__file__).resolve().parents[3]


def absent(name: str) -> str:
    return "%s is absent" % name


def _find(name: str):
    if name.endswith(".py"):
        path = REPO / name
        if not path.is_file():
            return None
        spec = importlib.util.spec_from_file_location("cq_" + path.parent.name.replace("-", "_") + "_" + path.stem, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    try:
        if importlib.util.find_spec(name) is None:
            return None
    except ModuleNotFoundError as exc:
        if exc.name and (name == exc.name or name.startswith(exc.name + ".")):
            return None
        raise
    return importlib.import_module(name)


def load(modules: dict) -> tuple:
    """``(SimpleNamespace(key=module), violations)``; a missing module is reported, never raised."""
    found, missing = {}, []
    for key, name in modules.items():
        module = _find(name)
        if module is None:
            missing.append(absent(name))
        found[key] = module
    return SimpleNamespace(**found), missing


def contract_message(req: str, violations: list) -> str:
    return "CONTRACT %s violated: %s" % (req, "; ".join(violations))


def run(req: str, check, modules: dict, tmp: Path) -> None:
    """Apply ``check`` to the real product, or report which product module is missing."""
    product, violations = load(modules)
    if not violations:
        violations = check(product, tmp)
    assert not violations, contract_message(req, violations)


class FakeContext:
    """The slice of Hermes's PluginContext a plugin registers through; other calls are no-ops."""

    def __init__(self):
        self.hooks, self.engines = {}, []

    def register_hook(self, name, callback, **kwargs):
        self.hooks.setdefault(name, []).append(callback)

    def register_context_engine(self, engine):
        self.engines.append(engine)

    def __getattr__(self, name):
        if name.startswith("register_") or name in ("inject_message", "ask_choice"):
            return lambda *args, **kwargs: None
        raise AttributeError(name)


@contextlib.contextmanager
def hermes_home(tmp: Path):
    """Point HERMES_HOME at ``tmp/hermes`` for the block; the spill root lives under it."""
    home = tmp / "hermes"
    home.mkdir(parents=True, exist_ok=True)
    old = os.environ.get("HERMES_HOME")
    os.environ["HERMES_HOME"] = str(home)
    try:
        yield home
    finally:
        if old is None:
            os.environ.pop("HERMES_HOME", None)
        else:
            os.environ["HERMES_HOME"] = old


def spill_dir(home: Path, session: str) -> Path:
    return home / "cache" / "recall-spill" / session


def spill_path_in(text: str, home: Path):
    """The first existing spill file named in ``text``, or None."""
    root = re.escape(str(home / "cache" / "recall-spill"))
    for match in re.finditer(root + r"/[^\s'\"()\[\]<>,`]+", text or ""):
        candidate = Path(match.group(0).rstrip(".:;"))
        if candidate.is_file():
            return candidate
    return None


class WarningLog(logging.Handler):
    def __init__(self):
        super().__init__(logging.WARNING)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@contextlib.contextmanager
def captured_warnings():
    handler, root = WarningLog(), logging.getLogger()
    old_level = root.level
    root.addHandler(handler)
    root.setLevel(min(old_level or logging.WARNING, logging.WARNING))
    try:
        yield handler.records
    finally:
        root.removeHandler(handler)
        root.setLevel(old_level)


def llm_response(text: str):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text), finish_reason="stop")])


@contextlib.contextmanager
def fake_llm(responder, *modules):
    """Replace ``call_llm`` (the summary model boundary) in the stock compressor and ``modules``."""
    import agent.auxiliary_client as aux
    import agent.context_compressor as stock

    calls = []

    def call_llm(**kwargs):
        calls.append(kwargs)
        return responder(len(calls), kwargs)

    targets = [stock, aux] + [m for m in modules if m is not None and hasattr(m, "call_llm")]
    saved = [(m, m.call_llm) for m in targets]
    for module, _ in saved:
        module.call_llm = call_llm
    try:
        yield calls
    finally:
        for module, original in saved:
            module.call_llm = original


def prompt_text(call: dict) -> str:
    return "\n".join(str(m.get("content")) for m in call.get("messages") or [])


def tokens(text: str) -> int:
    from agent.model_metadata import estimate_tokens_rough

    return estimate_tokens_rough(text)


def tool_call(cid: str, name: str, args: dict) -> dict:
    return {"role": "assistant", "content": "", "tool_calls": [
        {"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def tool_result(cid: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": cid, "content": content}


def content_of(messages: list) -> str:
    return "\n".join(str(m.get("content")) for m in messages)
