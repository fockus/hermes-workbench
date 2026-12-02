"""Entry points of the harness-runner e2e scenarios: fake harness CLIs installed, profile layers written, then the
plugin registered on a recording PluginContext (`hr_it_plugin.Plugin`) and a runner taken the way a consumer takes
it — `harnessrunner.api.Runner`, held as a `harnessrunner.api.HarnessRunner`."""

from pathlib import Path

from hr_it_plugin import DEEPSEEK, PI_DEEPSEEK, Plugin, user_layer
from hr_steps import make_spec

from harnessrunner.api import HarnessRunner, Runner, StepSpec


def start(fake_bin, layers: dict[str, str] | None = None, runner_args: dict | None = None,
          **fakes: dict) -> tuple[Plugin, HarnessRunner]:
    """Install each fake CLI with its config (`claude={...}`), write the user profile layers (Pi allows deepseek
    unless a layer says otherwise), register the plugin, and return it with a consumer's runner."""
    for name, config in fakes.items():
        fake_bin.install(name, **config)
    for harness, text in {"pi": PI_DEEPSEEK, **(layers or {})}.items():
        user_layer(harness, text)
    plugin, runner = Plugin(), Runner(**(runner_args or {}))
    assert isinstance(runner, HarnessRunner)
    return plugin, runner


def step(tmp_path: Path, harness: str = "claude-code", **overrides) -> StepSpec:
    """A StepSpec as a consumer builds it; a Pi step runs on the allowlisted deepseek model unless it names one."""
    model = {"model": DEEPSEEK} if harness == "pi" else {}
    return make_spec(tmp_path, **{"harness": harness, **model, **overrides})


def stdin_with(fake_bin, name: str, text: str) -> list[float]:
    """When each stdin line holding `text` reached the fake `name`."""
    return [r["t"] for r in fake_bin.stdin(name) if text in r["stdin"]]
