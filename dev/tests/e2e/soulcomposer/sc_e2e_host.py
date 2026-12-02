"""A private Hermes for the soul-composer end-to-end scenarios (Task 12).

``install`` gives a temporary Hermes home (``sc_home`` or one of its profiles) a ``plugins/`` folder linking
``soul-composer`` to the repo's ``soulcomposer`` and holding fake provider plugins written here (``plugin.yaml`` and an
``__init__.py`` with a no-op ``register`` and ``render_soul_brick``), enabled in its config.yaml. ``discover`` points
HERMES_HOME (in-process only) at that home and lets Hermes's own plugin manager load them as ``hermes_plugins.<slug>``;
commands run through the manager's ``_cli_commands`` and ``_attach_plugin_cli_command``, hooks through
``invoke_hook``. The links exist only under tmp_path; the live ``~/.hermes`` is never read for plugins nor written.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from sc_int_world import run_cli

REPO = Path(__file__).resolve().parents[3]
COMPOSER = REPO / "soulcomposer"
PROVIDER = '''"""A fake soul-brick provider of the soul-composer e2e tests."""
import pathlib

TEXT = %r


def register(ctx):
    return None


def render_soul_brick():
    if (pathlib.Path(__file__).parent / "broken").exists():
        raise RuntimeError("%s offline")
    return TEXT
'''


def install(home: Path, providers: dict[str, str], composer: bool = True) -> Path:
    """``<home>/plugins`` with soul-composer (linked) and one fake plugin per ``{name: rendered text}``, all enabled."""
    plugins = home / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    enabled = []
    if composer:
        (plugins / "soul-composer").symlink_to(COMPOSER, target_is_directory=True)
        enabled.append("soul-composer")
    for name, text in providers.items():
        folder = plugins / name
        folder.mkdir()
        (folder / "plugin.yaml").write_text("name: %s\nversion: 0.0.1\n" % name, encoding="utf-8")
        (folder / "__init__.py").write_text(PROVIDER % (text, name), encoding="utf-8")
        enabled.append(name)
    path = home / "config.yaml"
    config = (yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None) or {}
    config["plugins"] = {"enabled": enabled}
    path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return plugins


def break_provider(home: Path, name: str) -> None:
    """From now on the fake provider ``name`` of ``home`` raises on render."""
    (home / "plugins" / name / "broken").write_text("", encoding="utf-8")


def discover(home: Path, monkeypatch):
    """Hermes started in ``home``: its plugins discovered and loaded by the stock manager; returns that manager."""
    import hermes_cli.plugins as host_plugins
    from hermes_cli.config import DEFAULT_SOUL_MD

    monkeypatch.setenv("HERMES_HOME", str(home))
    host_plugins.discover_plugins(force=True)
    seeded = home / "SOUL.md"  # Hermes seeds a stock SOUL.md into a fresh home once (memoized per home)
    if seeded.is_file() and seeded.read_text(encoding="utf-8") == DEFAULT_SOUL_MD:
        seeded.unlink()
    return host_plugins.get_plugin_manager()


def run(*argv: str) -> tuple[int, str]:
    """``hermes soul <argv>`` over the current home's plugin commands; (exit code, stdout + stderr)."""
    import hermes_cli.plugins as host_plugins

    return run_cli(host_plugins.get_plugin_manager()._cli_commands, *argv)


def start() -> list:
    """A session start fired in the current home, as Hermes fires it."""
    import hermes_cli.plugins as host_plugins

    return host_plugins.invoke_hook("on_session_start", session_id="sc-e2e", model="fake", platform="cli")


def soul(hermes: Path, bot: str = "default") -> Path:
    return (hermes if bot == "default" else hermes / "profiles" / bot) / "SOUL.md"


def text(hermes: Path, bot: str = "default") -> str:
    return soul(hermes, bot).read_text(encoding="utf-8")
