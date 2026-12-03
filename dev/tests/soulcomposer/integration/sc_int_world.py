"""In-process Hermes for the soul-composer integration tests (Task 11): the real ``soulcomposer.register`` into a real
``PluginContext`` of a fresh ``PluginManager``; ``hermes soul`` runs through Hermes' own ``_attach_plugin_cli_command``
on a stock argparse tree, ``on_session_start`` through the manager's ``invoke_hook``.

External boundaries only: provider plugins are synthetic modules listed in the manager as loaded plugins (never the
real memory-bank/subagents packages), and ``hermes`` is a fake script first on PATH. HOME/HERMES_HOME are the
per-test ``sc_home`` of tests/soulcomposer/conftest.py; the live ~/.hermes is never read or written."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import sys
import types
from collections.abc import Callable
from pathlib import Path

import yaml

HEADER = re.compile(r"^<!-- soul-composer: build [0-9a-f]+ -->$")  # the providers' skip line (SPIKE.md § 6)
FAKE_HERMES = r'''
import json, os, shutil, sys
with open(os.environ["SC_HERMES_LOG"], "a") as fh:
    fh.write(json.dumps(sys.argv[1:]) + "\n")
args = sys.argv[1:]
if args[:2] == ["profile", "create"]:
    root = os.path.join(os.environ["HOME"], ".hermes")
    target = os.path.join(root, "profiles", args[2])
    os.makedirs(target)
    with open(os.path.join(target, "config.yaml"), "w") as fh:
        fh.write("model: fake\n")
    if "--clone-from" in args and os.path.isfile(os.path.join(root, "SOUL.md")):
        shutil.copy2(os.path.join(root, "SOUL.md"), os.path.join(target, "SOUL.md"))
'''


def here() -> str:
    from soulcomposer.team import this_host

    return this_host()


class World:
    """One Hermes process of the main profile with soul-composer loaded."""

    def __init__(self, hermes: Path):
        from hermes_cli.config import DEFAULT_SOUL_MD, ensure_hermes_home
        from hermes_cli.plugins import PluginManager
        from hermes_cli.plugins_context import PluginContext
        from hermes_cli.plugins_manifest import PluginManifest

        import soulcomposer

        self.root, self.store = hermes, hermes / "soul"
        ensure_hermes_home()  # memoized per home: Hermes seeds a stock SOUL.md once, here, not mid-test
        seeded = hermes / "SOUL.md"
        if seeded.is_file() and seeded.read_text(encoding="utf-8") == DEFAULT_SOUL_MD:
            seeded.unlink()  # a fresh test home holds no SOUL.md of its own
        self.manager = PluginManager()
        self.ctx = PluginContext(PluginManifest(name="soul-composer", key="soul-composer"), self.manager)
        soulcomposer.register(self.ctx)

    def provider(self, name: str, render: Callable[[], str], enabled: bool = True) -> types.ModuleType:
        """A loaded provider plugin of this home, as the loader lists it (a ``__home_`` module name)."""
        from hermes_cli.plugins import LoadedPlugin
        from hermes_cli.plugins_manifest import PluginManifest

        module = types.ModuleType("hermes_plugins.%s__home_000000000000" % name.replace("-", "_"))
        module.render_soul_brick = render
        manifest = PluginManifest(name=name, key=name)
        self.manager._plugins[name] = LoadedPlugin(manifest=manifest, module=module, enabled=enabled)
        return module

    def run(self, *argv: str) -> tuple[int, str]:
        return run_cli(self.manager._cli_commands, *argv)

    def start(self) -> list:
        """A session start as Hermes fires it in this home."""
        return self.manager.invoke_hook("on_session_start", session_id="sc-int", model="fake", platform="cli")

    def soul(self, bot: str = "default") -> Path:
        return (self.root if bot == "default" else self.root / "profiles" / bot) / "SOUL.md"

    def text(self, bot: str = "default") -> str:
        return self.soul(bot).read_text(encoding="utf-8")

    def profile(self, name: str) -> Path:
        folder = self.root / "profiles" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "config.yaml").write_text("model: fake\n", encoding="utf-8")
        return folder

    def brick(self, name: str, text: str) -> None:
        brick(self.root, name, text)

    def recipe(self, bot: str, names: list[str]) -> None:
        recipe(self.root, bot, names)

    def team(self, members: list[dict]) -> None:
        team(self.root, members)


def run_cli(commands: dict[str, dict], *argv: str) -> tuple[int, str]:
    """``hermes soul <argv>`` over ``commands`` attached by Hermes' own ``_attach_plugin_cli_command`` on a stock
    argparse tree; (exit code, stdout + stderr)."""
    from hermes_cli.main import _attach_plugin_cli_command

    parser = argparse.ArgumentParser(prog="hermes")
    sub = parser.add_subparsers(dest="command")
    for name, info in commands.items():
        _attach_plugin_cli_command(sub, {"name": name, **info})
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
        try:
            args = parser.parse_args(["soul", *argv])
            rc = args.func(args)
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 2
    return rc, out.getvalue()


def put(hermes: Path, rel: str, text: str) -> None:
    """``<hermes>/soul/<rel>`` as the user writes it: folders 0755, the file 0644."""
    path = hermes / "soul" / rel
    for folder in reversed([path.parent, *path.parent.parents]):
        if hermes in folder.parents:
            folder.mkdir(mode=0o755, exist_ok=True)
            folder.chmod(0o755)
    path.write_text(text, encoding="utf-8")
    path.chmod(0o644)


def brick(hermes: Path, name: str, text: str) -> None:
    put(hermes, "bricks/%s.md" % name, text)


def recipe(hermes: Path, bot: str, names: list[str]) -> None:
    put(hermes, "recipes/%s.yaml" % bot, yaml.safe_dump({"bricks": names}))


def team(hermes: Path, members: list[dict]) -> None:
    put(hermes, "team.yaml", yaml.safe_dump({"members": members}, sort_keys=False))


def member(profile: str, role: str, zone: str, bricks: list[str], reports_to: str | None = None,
           host: str | None = None) -> dict:
    out = {"profile": profile, "role": role, "zone": zone, "host": host or here(), "bricks": bricks}
    if reports_to:
        out["reports_to"] = reports_to
    return out


def stamp(path: Path) -> tuple:
    st = path.stat()
    return st.st_ino, st.st_mtime_ns, path.read_bytes()


def fake_hermes(tmp_path: Path, monkeypatch) -> Path:
    """``hermes`` first on PATH: logs its argv to the returned file and makes ``profile create <name>``."""
    folder = tmp_path / "bin"
    folder.mkdir()
    script = folder / "hermes"
    script.write_text("#!%s -I\n%s" % (sys.executable, FAKE_HERMES), encoding="utf-8")
    script.chmod(0o755)
    log = tmp_path / "hermes.jsonl"
    monkeypatch.setenv("PATH", os.pathsep.join([str(folder), os.environ.get("PATH", "")]))
    monkeypatch.setenv("SC_HERMES_LOG", str(log))
    return log


def calls(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()] if log.exists() else []
