"""A conforming reference soul-composer: the fixture the checker unit tests run every check against.

``broken`` names requirements this instance deliberately violates, which turns it into the violating
fixture of that one check; ``REQ-NNN:<variant>`` selects another shape of the same check's fixture (a
further wrong implementation, or a correct one of another form; test_sc_contract_checkers.py lists them). It is a test double, never imported by product code. Commands live in
sc_contract_reference_cli.py.
"""

from __future__ import annotations

import hashlib
import logging
import os
import platform
import socket
import stat
import sys
from pathlib import Path

import yaml

log = logging.getLogger("sc_contract_reference")
LIMIT = 16000


class Skip(Exception):
    """A brick that cannot be had: the bot is skipped and keeps its SOUL.md."""


class TeamError(Exception):
    """A team.yaml the build refuses."""


def digest(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]


def split(data: str) -> tuple[str | None, str]:
    first, _, rest = data.partition("\n")
    if first.startswith("<!-- soul-composer: build ") and first.endswith(" -->"):
        return first[len("<!-- soul-composer: build "):-4], rest
    return None, data


def write(path: Path, data: str) -> None:
    tmp = path.with_name(".%s.tmp" % path.name)
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(data)
    os.replace(tmp, path)


class Ref:
    def __init__(self, broken: set, ctx=None):
        self.broken, self.ctx, self.bound = broken, ctx, {}

    def b(self, req: str) -> bool:
        return req in self.broken

    @property
    def root(self) -> Path:
        return Path.home() / ".hermes"

    @property
    def soul(self) -> Path:
        return self.root / "soul"

    def home_of(self, name: str) -> Path:
        return self.root if name == "default" else self.root / "profiles" / name

    def host(self) -> str:
        name = platform.node() if self.b("REQ-019:platform") else (
            os.uname().nodename if self.b("REQ-019:uname") else socket.gethostname())
        return name.split(".")[0].lower()

    # ── store and team ──
    def untrusted(self) -> list[Path]:
        if self.b("REQ-020"):
            return []
        bad = []
        for folder in (self.soul, self.soul / "bricks", self.soul / "roles", self.soul / "recipes"):
            if folder.is_dir():
                st = folder.stat()
                if st.st_uid != os.getuid() or st.st_mode & (stat.S_IWOTH | stat.S_IWGRP):
                    bad.append(folder)
        return bad

    def members(self) -> list[dict]:
        path = self.soul / "team.yaml"
        data = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None
        return list((data or {}).get("members") or [])

    def validate(self, members: list[dict]) -> None:
        if self.b("REQ-008"):
            return
        names = {m["profile"] for m in members}
        for m in members:
            if m.get("reports_to") and m["reports_to"] not in names:
                raise TeamError("%s reports to an unknown member %s" % (m["profile"], m["reports_to"]))
        lead = {m["profile"]: m.get("reports_to") for m in members}
        for name in names:
            seen, at = set(), name
            while at:
                if at in seen:
                    raise TeamError("reports_to cycle through %s" % at)
                seen.add(at)
                at = lead.get(at)

    def local(self, members: list[dict]) -> list[dict]:
        return [m for m in members if self.b("REQ-019") or m.get("host") == self.host()]

    def recipe(self, m: dict) -> list:
        path = self.soul / "recipes" / ("%s.yaml" % m["profile"])
        if path.is_file():
            return list((yaml.safe_load(path.read_text(encoding="utf-8")) or {}).get("bricks") or [])
        return list(m.get("bricks") or [])

    # ── bricks ──
    def provider(self, name: str, keep: bool = True) -> str:
        """The provider's render; "" (brick omitted) when it is disabled; its cache only when it raises."""
        cache, stale = self.soul / ".cache" / ("%s.md" % name), self.b("REQ-005:stale")
        mod = sys.modules.get("hermes_plugins.%s" % name.replace("-", "_"))
        if (self.b("REQ-005") or (mod is None and self.b("REQ-005:unloaded"))) and cache.is_file():
            return cache.read_text(encoding="utf-8")
        if (mod is None and not stale) or (self.b("REQ-005:probe") and not self.ctx.has_plugin(name)):
            return ""
        try:
            text = (self.bound.get(name) or mod.render_soul_brick)()
            text = text.strip() if text or stale else ""
        except Exception as exc:  # noqa: BLE001 - a raising provider falls back to the cache
            if self.b("REQ-015") or not cache.is_file():
                raise Skip("provider:%s" % name) from exc
            log.warning("soul-composer: provider %s failed (%s); using its cached render", name, type(exc).__name__)
            return cache.read_text(encoding="utf-8")
        if text and keep and not (self.b("REQ-015:once") and cache.is_file()):
            cache.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            write(cache, text)
        return text

    def brick(self, name: str, m: dict, members: list[dict]) -> str:
        if name == "team":
            return self.team_block(m, members)
        if name.startswith("provider:"):
            return self.provider(name.split(":", 1)[1])
        path = self.soul / "bricks" / ("%s.md" % name)
        if not path.is_file():
            raise Skip(name)
        return path.read_text(encoding="utf-8").strip()

    def handle(self, m: dict) -> str:
        return m["profile"] if m.get("host") == self.host() else "@%s/%s" % (m["host"], m["profile"])

    def team_block(self, m: dict, members: list[dict]) -> str:
        me, lead = m["profile"], m.get("reports_to")
        by = {x["profile"]: x for x in members}
        reports = [self.handle(x) for x in members if x.get("reports_to") == me]
        peers = [self.handle(x) for x in members if x["profile"] not in (me, lead)
                 and (not x.get("reports_to") or x.get("reports_to") == lead)]
        links = [] if self.b("REQ-007:roster") else [
            "Lead: %s" % (self.handle(by[lead]) if lead in by else "none"),
            "Reports: %s" % (", ".join(reports) or "none"), "Peers: %s" % (", ".join(peers) or "none")][2 * self.b("REQ-007:peers-only"):]
        lines = ["## Team", "You are %s, role: %s. Your zone: %s." % (me, m["role"], m["zone"])] + links + [
                 "Zones:"] + ["- %s (%s): %s" % (self.handle(x), x["role"], x["zone"]) for x in members]
        if not self.b("REQ-007"):
            lines.append("Hand a task to its owner: message_agent(target=<profile>) on this machine, "
                         "`hermes peer dm <host>/<profile>` (@host/profile) for a member on another machine.")
        return "\n".join(lines)

    def assemble(self, m: dict, members: list[dict]) -> tuple[str, list]:
        parts, sizes = [], []
        recipe = self.recipe(m)
        for name in sorted(recipe) if self.b("REQ-001:sorted") else recipe:
            if self.b("REQ-001") and name.startswith("provider:"):
                continue  # the violating fixture: provider bricks left out
            try:
                text = self.brick(name, m, members)
            except Skip:
                if self.b("REQ-014"):
                    continue
                raise
            if not text:
                continue
            parts.append(text)
            sizes.append((name, len(text)))
        return "\n\n".join(parts) + "\n", sizes

    # ── build ──
    def build_all(self, force: bool = False) -> int:
        bad = self.untrusted()
        if bad:
            print("soul-composer: refused to read %s: not yours or writable by others" % ", ".join(map(str, bad)))
            return 1
        members = self.members()
        try:
            self.validate(members)
        except TeamError as exc:
            print("soul-composer: build refused, nothing written: %s" % exc)
            return 1
        rc = 0
        for m in self.local(members):
            home = self.home_of(m["profile"])
            if not (home / "config.yaml").is_file():
                print("soul-composer: %s has no profile on this machine; skipped" % m["profile"])
                continue
            rc |= self.build_one(m, members, home, force) == "skipped"
            self.sync_description(m, home)
        if self.b("REQ-006"):
            names = {m["profile"] for m in members}
            for home in (self.root / "profiles").glob("*"):
                if home.name not in names:
                    write(home / "SOUL.md", "<!-- soul-composer: build 0 -->\noutsider\n")
        return rc

    def build_one(self, m: dict, members: list[dict], home: Path, force: bool) -> str:
        name, path = m["profile"], home / "SOUL.md"
        try:
            body, sizes = self.assemble(m, members)
        except Skip as exc:
            print("soul-composer: %s: missing brick %s; its SOUL.md is kept" % (name, exc))
            return "skipped"
        if len(body) > LIMIT and not self.b("REQ-016"):
            log.warning("soul-composer: %s SOUL is %d characters (over %d):\n%s", name, len(body), LIMIT,
                        "\n".join("  - %s: %s chars" % (n, ("{:,}" if self.b("REQ-016:comma") else "{}").format(k))
                                  for n, k in sizes))
        old = path.read_text(encoding="utf-8") if path.is_file() else None
        if old is not None and self.b("REQ-003:hash-skip"):  # wrong: no hand-edit detection at all
            if split(old)[0] == digest(body) and not force:
                print("soul-composer: %s: unchanged" % name)
                return "unchanged"
            write(home / "SOUL.md.bak", old)
        elif old is not None:
            stored, old_body = split(old)
            if stored is None or digest(old_body) != stored:
                if not force and not self.b("REQ-003"):
                    log.warning("soul-composer: %s: SOUL.md was edited by hand since its build; left as is "
                                "(hermes soul absorb %s; build --force overwrites)", name, name)
                    return "hand_edited"
                if not self.b("REQ-003"):
                    write(home / "SOUL.md.bak", old)
            elif stored == digest(body) and not self.b("REQ-002"):
                return "unchanged"
        write(path, "<!-- soul-composer: build %s -->\n%s" % (digest(body), body))
        return "written"

    def sync_description(self, m: dict, home: Path) -> None:
        """Role into profile.yaml unless the description is hand-written: not auto, not the one we wrote."""
        path, mine = home / "profile.yaml", self.soul / ".cache" / "descriptions.yaml"
        data = (yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None) or {}
        owned = (yaml.safe_load(mine.read_text(encoding="utf-8")) if mine.is_file() else None) or {}
        desc = str(data.get("description") or "").strip()
        ours = desc == owned.get(m["profile"]) and not self.b("REQ-009:stale")
        if desc == m["role"] or (desc and not data.get("description_auto") and not ours and not self.b("REQ-009")):
            return
        data.update(description=m["role"], description_auto=False)
        write(path, yaml.safe_dump(data))
        mine.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        write(mine, yaml.safe_dump({**owned, m["profile"]: m["role"]}))

    def hand_edited(self, home: Path) -> bool:
        path = home / "SOUL.md"
        if not path.is_file():
            return False
        stored, body = split(path.read_text(encoding="utf-8"))
        return stored is not None and digest(body) != stored

    def on_session_start(self) -> None:
        main = Path(os.environ.get("HERMES_HOME", "")).resolve() == self.root.resolve()
        if main or self.b("REQ-010"):
            self.build_all()


def reference_loader(env, broken: set):
    """``load(profile="default")`` registering the reference plugin in that profile."""
    from sc_contract_harness import RecordingContext, Surface
    from sc_contract_reference_cli import RefCli

    def load(profile_name: str = "default") -> Surface:
        os.environ["HERMES_HOME"] = str(env.profile(profile_name))
        ctx = RecordingContext(profile_name)
        ref = Ref(broken, ctx)
        cli = RefCli(ref)
        if "REQ-011:bound" in broken:  # a product binding the seam at import time
            from hermes_cli.profiles import create_profile

            cli.create_profile = create_profile
        ctx.register_cli_command("soul", "soul-composer: build|new|import|absorb|doctor|pull|push",
                                 cli.setup, cli.handle)

        async def on_session_start_async(**_kw):
            ref.on_session_start()

        hook = on_session_start_async if "REQ-010:async" in broken else ref.on_session_start
        ctx.register_hook("on_session_start", hook)
        return Surface(ctx, env, "REFERENCE")

    return load
