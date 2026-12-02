"""Fixture store of the soul-composer checkers: bricks, team.yaml + recipes, profiles, fake providers,
and the byte-level probes the checks compare (header hash, stamps, snapshots)."""

from __future__ import annotations

import re
import sys
import types
import uuid
from pathlib import Path
from typing import Callable

import yaml

# The header both providers detect (memory-bank soul.py:49, subagents soul.py:48), read as text.
HEADER = re.compile("^(?:﻿)?[ \t]*<!-- soul-composer: build ([0-9a-f]+) -->[ \t]*$")
MB_START, MB_END = "<!-- mb-rules:start -->", "<!-- mb-rules:end -->"
OR_START, OR_END = "<!-- orchestrator:start -->", "<!-- orchestrator:end -->"


def token(label: str) -> str:
    return "%s-%s" % (label, uuid.uuid4().hex[:10])


def brick(env, name: str, text: str) -> None:
    folder = env.soul / "bricks"
    folder.mkdir(parents=True, exist_ok=True, mode=0o755)
    (folder / ("%s.md" % name)).write_text(text, encoding="utf-8")


def profile(env, name: str, meta: dict | None = None, config: dict | None = None) -> Path:
    home = env.profile(name)
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(yaml.safe_dump(config or {"model": "fake"}), encoding="utf-8")
    if meta is not None:
        (home / "profile.yaml").write_text(yaml.safe_dump(meta), encoding="utf-8")
    return home


def member(name: str, role: str, zone: str, bricks: list, reports_to: str | None = None,
           host: str = "mac") -> dict:
    out = {"profile": name, "role": role, "zone": zone, "host": host, "bricks": list(bricks)}
    if reports_to:
        out["reports_to"] = reports_to
    return out


def team(env, members: list, profiles: bool = True) -> None:
    """team.yaml plus recipes/<profile>.yaml, and a profile folder for each member when ``profiles``."""
    (env.soul / "recipes").mkdir(parents=True, exist_ok=True, mode=0o755)
    env.soul.chmod(0o755)
    (env.soul / "team.yaml").write_text(yaml.safe_dump({"members": members}, sort_keys=False), encoding="utf-8")
    for m in members:
        (env.soul / "recipes" / ("%s.yaml" % m["profile"])).write_text(
            yaml.safe_dump({"bricks": m["bricks"]}), encoding="utf-8")
        if profiles and not (env.profile(m["profile"]) / "config.yaml").exists():
            profile(env, m["profile"])


def team_members(env) -> list:
    data = yaml.safe_load((env.soul / "team.yaml").read_text(encoding="utf-8")) or {}
    found = data.get("members") if isinstance(data, dict) else None
    return found if isinstance(found, list) else []


def providers(monkeypatch, **renders: Callable[[], str]) -> None:
    """Fake provider plugins as Hermes' loader names them: ``hermes_plugins.<slug>.render_soul_brick``."""
    if "hermes_plugins" not in sys.modules:
        parent = types.ModuleType("hermes_plugins")
        parent.__path__ = []
        monkeypatch.setitem(sys.modules, "hermes_plugins", parent)
    for slug, render in renders.items():
        mod = types.ModuleType("hermes_plugins.%s" % slug)
        mod.render_soul_brick = render
        monkeypatch.setitem(sys.modules, "hermes_plugins.%s" % slug, mod)


def basic(env, monkeypatch) -> dict:
    """identity + working bricks, a memory-bank provider; bots default (with rules) and coder."""
    t = {"identity": token("identity"), "working": token("working"), "rules": token("rules")}
    brick(env, "identity", "# Identity\nYou are a careful assistant %s.\n" % t["identity"])
    brick(env, "working", "## Working rules\n- Check before you claim %s.\n" % t["working"])
    rules = "%s\n## Key rules\n- %s\n%s" % (MB_START, t["rules"], MB_END)
    providers(monkeypatch, memory_bank=lambda: rules)
    team(env, [member("default", "lead", "planning", ["identity", "provider:memory-bank", "working"]),
               member("coder", "coder", "code", ["identity", "working"], reports_to="default")])
    return t


def text(path: Path) -> str | None:
    return path.read_text(encoding="utf-8") if path.is_file() else None


def read(path: Path) -> bytes | None:
    return path.read_bytes() if path.is_file() else None


def stamp(path: Path) -> tuple | None:
    if not path.is_file():
        return None
    st = path.stat()
    return st.st_ino, st.st_mtime_ns, st.st_size


def header_hash(data: bytes | str | None) -> str | None:
    if not data:
        return None
    raw = data.decode("utf-8", "replace") if isinstance(data, bytes) else data
    match = HEADER.match(raw.split("\n", 1)[0].rstrip("\r"))
    return match.group(1) if match else None


def body(data: str) -> str:
    return data.split("\n", 1)[1] if "\n" in data else ""


def squash(value: str) -> str:
    return "".join(value.split())


def snapshot(root: Path, skip: tuple = ("soul", "logs")) -> dict:
    """(stamp, bytes) of every file under root except the given top-level folders."""
    out = {}
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if rel.parts[0] in skip or not path.is_file():
            continue
        out[str(rel)] = (stamp(path), path.read_bytes())
    return out


def holds_copy(root: Path, data: bytes, besides: Path) -> bool:
    """Some file under root other than ``besides`` holds exactly these bytes (a backup)."""
    for path in root.rglob("*"):
        if path.is_file() and path != besides and path.stat().st_size == len(data) and path.read_bytes() == data:
            return True
    return False


def in_order(haystack: str, needles: list) -> bool:
    at = -1
    for needle in needles:
        at = haystack.find(needle, at + 1)
        if at < 0:
            return False
    return True
