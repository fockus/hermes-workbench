"""harness-runner: runs pipeline steps in headless Claude Code, Codex and Pi through one step
contract (StepSpec, StepResult, HarnessRunner in `api.py`; `Runner` implements it). ultracode,
workflow-engine and hermes-subagents import these names from the package."""

from __future__ import annotations

import contextvars
import inspect
import logging
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from .api import HarnessRunner, StepResult, StepSpec

if TYPE_CHECKING:
    from .runner import Runner

__all__ = ["HarnessRunner", "Runner", "StepResult", "StepSpec", "register"]
logger = logging.getLogger(__name__)
CLI_HELP = "Harness runner: `hermes harness doctor` checks every harness profile, login and Memory Bank install"


def __getattr__(name: str):
    if name == "Runner":  # lazy: the facade pulls in Hermes modules, the contract types do not
        from .runner import Runner

        return Runner
    raise AttributeError("module %r has no attribute %r" % (__name__, name))


def register(ctx) -> None:
    """Hermes plugin entry point: the harness_* tools, `hermes harness doctor` and the start-time CLI check.

    A build error or a PluginContext whose seams changed registers nothing and logs one warning. Once
    registration has begun, an error from a seam propagates, so Hermes rolls back what was registered. The
    start-time CLI check only starts here: a harness whose CLI lost a flag is disabled with a warning while
    the others keep working."""
    try:
        from . import adapters, auth, profiles, tools  # noqa: F401 - a broken build fails here, not in a check
    except Exception as exc:  # a broken build must not break Hermes start
        logger.warning("harness-runner not loaded: %s: %s", type(exc).__name__, exc)
        return
    entries: list[tuple[str, dict]] = [("register_tool", dict(name=name, toolset=tools.TOOLSET, schema=schema, handler=handler))
               for name, schema, handler in tools.TOOLS]
    try:
        from .kanban_tool import registration

        if optional := registration(ctx):
            entries.append(("register_tool", optional))
    except ImportError:
        logger.debug("Kanban delegation unavailable on this Hermes host", exc_info=True)
    entries.append(("register_cli_command", dict(name="harness", help=CLI_HELP, setup_fn=tools.setup_cli,
                                                 handler_fn=tools.cli, description=CLI_HELP)))
    try:
        for seam, kwargs in entries:  # check every seam's shape before registering anything
            inspect.signature(getattr(ctx, seam)).bind(**kwargs)
    except Exception as exc:
        logger.warning("harness-runner not registered: the Hermes plugin seams changed: %s: %s",
                       type(exc).__name__, exc)
        return
    for seam, kwargs in entries:
        getattr(ctx, seam)(**kwargs)
    _check_clis(list(adapters.MODULES), Path.cwd())


def _check_clis(harnesses: list[str], cwd: Path) -> None:
    """The start-time CLI check (REQ-026), one thread per harness, started and not waited for: Hermes allows
    10 s for import plus register. Each thread runs in a copy of the caller's context, so it reads the Hermes
    profile that registered the plugin; a step waits only for the check of its own CLI (`cli_availability`
    locks per CLI build)."""
    for harness in harnesses:
        threading.Thread(target=contextvars.copy_context().run, args=(_check_cli, harness, cwd),
                         name="harness-runner-check:" + harness, daemon=True).start()


def _check_cli(harness: str, cwd: Path) -> None:
    from . import profiles
    from .auth import child_env
    from .observe import mask

    try:  # warns and disables the harness whose CLI changed; one broken profile leaves the others working
        profiles.cli_availability(profiles.load_profile(harness, cwd), child_env(harness, cwd / ".memory-bank"))
    except Exception as exc:  # a profile's source line can carry a secret
        logger.warning("harness-runner: %s not checked: %s", harness, mask("%s: %s" % (type(exc).__name__, exc)))
