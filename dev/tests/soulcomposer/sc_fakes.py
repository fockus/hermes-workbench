"""Fakes of the soul-composer tests: a recording PluginContext, a brick resolver and the fixture store.

Named sc_fakes (not fakes) because tests/ helper folders share one sys.path and basenames collide.
"""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace
from typing import Callable

FIXTURE_STORE = Path(__file__).with_name("fixtures") / "soul"


class FakeContext:
    """The PluginContext subset soul-composer registers through, recorded instead of installed."""

    def __init__(self):
        self.cli: dict[str, SimpleNamespace] = {}
        self.hooks: dict[str, list[Callable]] = {}

    def register_cli_command(self, name: str, help: str, setup_fn: Callable, handler_fn: Callable | None = None,
                             description: str = "") -> None:
        self.cli[name] = SimpleNamespace(help=help, setup_fn=setup_fn, handler_fn=handler_fn)

    def register_hook(self, hook_name: str, callback: Callable, **_kw) -> None:
        self.hooks.setdefault(hook_name, []).append(callback)


def resolver(texts: dict[str, str | None]) -> Callable[[str, str], str | None]:
    """A ``provider:``/``team`` resolver from fixed texts; a name it does not know raises MissingBrick."""
    from soulcomposer.bricks import MissingBrick

    def resolve(name: str, bot: str) -> str | None:
        if name not in texts:
            raise MissingBrick(name)
        return texts[name]

    return resolve


def install_store(hermes: Path) -> Path:
    """A copy of tests/soulcomposer/fixtures/soul at ``<hermes>/soul``, folders 0755 and files 0644."""
    store = hermes / "soul"
    shutil.copytree(FIXTURE_STORE, store)
    for path in [store, *store.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)
    return store


def profile(hermes: Path, name: str) -> Path:
    """A named profile ``<hermes>/profiles/<name>`` with an identity file."""
    folder = hermes / "profiles" / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.yaml").write_text("model: fake\n", encoding="utf-8")
    return folder
