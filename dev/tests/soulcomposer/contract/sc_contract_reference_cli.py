"""Reference soul-composer commands: absorb, doctor, new, import, pull, push (test double)."""

from __future__ import annotations

import difflib
import io
import itertools
import re
import subprocess
import sys
import tarfile

import yaml
from sc_contract_reference import LIMIT, Ref, Skip, TeamError, digest, split, write

_BLOCKS = re.compile(r"(<!-- mb-rules:start -->.*?<!-- mb-rules:end -->|"
                     r"<!-- orchestrator:start -->.*?<!-- orchestrator:end -->)", re.DOTALL)
_SWAP = ("rm -rf ~/.hermes/soul.new && mkdir -p ~/.hermes/soul.new && tar -xf - -C ~/.hermes/soul.new && "
         "rm -rf ~/.hermes/soul.old && { [ ! -e ~/.hermes/soul ] || mv ~/.hermes/soul ~/.hermes/soul.old; } && "
         "mv ~/.hermes/soul.new ~/.hermes/soul && ")
# The old store stays until the remote build succeeds; only a failed build puts it back.
_PUSH = _SWAP + ("{ hermes soul build || { rm -rf ~/.hermes/soul; mv ~/.hermes/soul.old ~/.hermes/soul; exit 1; }; } && "
                 "{ rm -rf ~/.hermes/soul.old || echo 'soul-composer: ~/.hermes/soul.old left behind' >&2; }")
_PUSH_RM_OLD = _SWAP + "rm -rf ~/.hermes/soul.old && hermes soul build"
_PUSH_IN_PLACE = ("rm -rf ~/.hermes/soul && mkdir -p ~/.hermes/soul && tar -xf - -C ~/.hermes/soul && "
                  "hermes soul build")


def _squash(text: str) -> str:
    return "".join(text.split())


class RefCli:
    def __init__(self, ref: Ref):
        self.ref, self.create_profile = ref, None
        if ref.b("REQ-005:bound"):  # a product binding the provider renders at register()
            mods = {n: sys.modules.get("hermes_plugins.%s" % n.replace("-", "_")) for n in ("memory-bank", "subagents")}
            ref.bound = {n: m.render_soul_brick for n, m in mods.items() if m is not None}

    @staticmethod
    def setup(parser) -> None:
        sub = parser.add_subparsers(dest="soul_cmd", required=True)
        sub.add_parser("build").add_argument("--force", action="store_true")
        new = sub.add_parser("new")
        new.add_argument("name")
        new.add_argument("--role", required=True)
        sub.add_parser("absorb").add_argument("bot")
        sub.add_parser("push").add_argument("host")
        for name in ("import", "doctor", "pull"):
            sub.add_parser(name)

    def handle(self, args) -> int:
        cmd = args.soul_cmd
        if cmd == "build":
            if self.ref.b("REQ-008:soul-first"):  # wrong: the store is touched before team.yaml is validated
                (self.ref.soul / ".cache").mkdir(parents=True, exist_ok=True)
                write(self.ref.soul / ".cache" / "touched", "x\n")
            if args.force and self.ref.b("REQ-003:force-drop"):  # wrong: --force loses a brick
                self.ref.recipe = lambda m, _o=self.ref.recipe: [n for n in _o(m) if n != "working"]
            return self.ref.build_all(force=args.force)
        if cmd == "new":
            return self.new(args.name, args.role)
        if cmd == "absorb":
            return self.absorb(args.bot)
        if cmd == "push":
            return self.push(args.host)
        return {"import": self.import_main, "doctor": self.doctor, "pull": self.pull}[cmd]()

    def _member(self, name: str) -> tuple[dict | None, list]:
        members = self.ref.members()
        return next((m for m in members if m["profile"] == name), None), members

    def absorb(self, bot: str) -> int:
        m, members = self._member(bot)
        path = self.ref.home_of(bot) / "SOUL.md"
        if m is None or not path.is_file():
            print("soul-composer: %s is not a built team bot" % bot)
            return 1
        built, _ = self.ref.assemble(m, members)
        _, current = split(path.read_text(encoding="utf-8"))
        if not self.ref.b("REQ-004"):
            print("".join(difflib.unified_diff(built.splitlines(True), current.splitlines(True),
                                               "build", "SOUL.md")))
        return 0

    def doctor(self) -> int:
        ref, members = self.ref, self.ref.members()
        if ref.b("REQ-012:table"):  # wrong: a status table naming everything, diagnosing nothing
            for p in ["default"] + sorted(p.name for p in (ref.root / "profiles").glob("*")):
                print("profile %s" % p)
            for m in members:
                print("member %s host %s role %s" % (m["profile"], m["host"], m["role"]))
            return 0
        try:
            ref.validate(members)
            rc = 0
        except TeamError as exc:
            print("doctor: team.yaml refused: %s" % exc)
            rc = 1
        local = ref.local(members)
        listed = {m["profile"] for m in local}
        profiles = ["default"] + sorted(p.name for p in (ref.root / "profiles").glob("*")
                                        if (p / "config.yaml").is_file())
        for name in profiles:
            if name not in listed:
                print("doctor: profile %s is not in team.yaml" % name)
        for m in local:
            home = ref.home_of(m["profile"])
            if not (home / "config.yaml").is_file():
                print("doctor: member %s has no profile here (hermes soul new %s --role %s)"
                      % (m["profile"], m["profile"], m["role"]))
                continue
            soul = home / "SOUL.md"
            if ref.hand_edited(home):
                print("doctor: %s: SOUL.md edited by hand (hermes soul absorb %s)" % (m["profile"], m["profile"]))
            if soul.is_file() and len(soul.read_text(encoding="utf-8")) > LIMIT:
                print("doctor: %s: SOUL.md is over %d characters" % (m["profile"], LIMIT))
            meta = home / "profile.yaml"
            desc = str(((yaml.safe_load(meta.read_text(encoding="utf-8")) if meta.is_file() else None) or {})
                       .get("description") or "").strip()
            if desc and desc != m["role"]:
                print("doctor: %s: profile.yaml description differs from its role (mismatch)" % m["profile"])
        config = yaml.safe_load((ref.root / "config.yaml").read_text(encoding="utf-8")) or {}
        peers = config.get("bot_peers") if isinstance(config.get("bot_peers"), dict) else {}
        for host in sorted({m["host"] for m in members if m.get("host") != ref.host()}):
            if host not in peers and not ref.b("REQ-012"):
                print("doctor: host %s is not in bot_peers" % host)
        return rc

    def _create(self, name: str, role: str) -> str | None:
        """The profile through Hermes: in process (seam bound at import, or a full clone), else the CLI."""
        if self.create_profile is not None:
            self.create_profile(name, clone_config=True)
            return None
        if self.ref.b("REQ-011:clone-all"):
            import hermes_cli.profiles as profiles

            profiles.create_profile(name, clone_all=True)
            return None
        clone = [] if self.ref.b("REQ-011") else ["--clone"]
        argv = [*clone, name] if self.ref.b("REQ-011:flag-first") else [name, *clone]
        if self.ref.b("REQ-011:described"):  # stock `--description` in front of the name
            argv = ["--description", "the team's %s" % role, *argv]
        elif self.ref.b("REQ-011:clone-from-all"):  # wrong: a full clone, not --clone
            argv = [name, "--clone-from", "default", "--clone-all"]
        done = subprocess.run(["hermes", "profile", "create", *argv], capture_output=True, text=True,
                              stdin=subprocess.DEVNULL)
        return (done.stderr.strip() or "exit %d" % done.returncode) if done.returncode else None

    def new(self, name: str, role: str) -> int:
        failed = self._create(name, role)
        if failed:
            print("soul-composer: hermes profile create failed: %s" % failed)
            return 1
        members = self.ref.members()
        main = next((m for m in members if m["profile"] == "default"), None)
        bricks = list(main["bricks"]) if main else ["team"]
        m = {"profile": name, "role": role, "zone": role, "host": self.ref.host(), "bricks": bricks}
        members.append(m)
        write(self.ref.soul / "team.yaml", yaml.safe_dump({"members": members}, sort_keys=False))
        write(self.ref.soul / "recipes" / ("%s.yaml" % name), yaml.safe_dump({"bricks": bricks}))
        return int(self.ref.build_one(m, members, self.ref.home_of(name), force=False) != "written")

    def import_main(self) -> int:
        ref, main = self.ref, self.ref.root / "SOUL.md"
        original = main.read_text(encoding="utf-8")
        recipe, own = [], {}
        taken = {p.stem for p in (ref.soul / "bricks").glob("*.md")}
        for piece in (p.strip() for p in _BLOCKS.split(original)):
            if piece.startswith("<!-- mb-rules:start"):
                recipe.append("provider:memory-bank")
            elif piece.startswith("<!-- orchestrator:start"):
                recipe.append("provider:subagents")
            elif piece:
                name = next(n for n in ("main-%d" % k for k in itertools.count()) if n not in taken)
                taken.add(name)
                own[name] = piece
                recipe.append(name)
        if ref.b("REQ-013:clobber"):  # wrong: the store is written before the build is verified
            self._store(own, recipe)
        try:
            body = "\n\n".join(own[n] if n in own else ref.provider(n.split(":", 1)[1], keep=False)
                               for n in recipe) + "\n"
        except Skip as exc:
            print("soul-composer: import: provider %s unavailable; nothing written" % exc)
            return 1
        if _squash(body) != _squash(original) and not ref.b("REQ-013"):
            print("soul-composer: import: the build differs from SOUL.md; nothing written")
            print("".join(difflib.unified_diff(original.splitlines(True), body.splitlines(True))))
            return 1
        paragraphs = [p.strip() for p in original.split("\n\n") if len(p.strip()) > 20]
        for p in sorted({p for p in paragraphs if paragraphs.count(p) > 1}):
            print("soul-composer: import: duplicated paragraph: %s" % p[:60])
        if not ref.b("REQ-013:header-only"):  # REQ-013:partial (wrong) stores a recipe without its tail
            self._store(own, recipe[:2] if ref.b("REQ-013:partial") else recipe)
        if not ref.b("REQ-013"):
            write(ref.root / "SOUL.md.bak", original)
        write(main, "<!-- soul-composer: build %s -->\n%s" % (digest(body), body))
        return 0

    def _store(self, own: dict, recipe: list) -> None:
        """Bricks, the main bot's recipe and its team.yaml member on this host, so `build` finds it."""
        ref = self.ref
        for folder in ("bricks", "recipes"):
            (ref.soul / folder).mkdir(parents=True, mode=0o755, exist_ok=True)
        for name, text in own.items():
            write(ref.soul / "bricks" / ("%s.md" % name), text + "\n")
        write(ref.soul / "recipes" / "default.yaml", yaml.safe_dump({"bricks": recipe}))
        members = ref.members()
        if any(m["profile"] == "default" for m in members):
            members = [dict(m, bricks=recipe) if m["profile"] == "default" else m for m in members]
        else:
            members.insert(0, {"profile": "default", "role": "lead", "zone": "main", "host": ref.host(),
                               "bricks": recipe})
        write(ref.soul / "team.yaml", yaml.safe_dump({"members": members}, sort_keys=False))

    def pull(self) -> int:
        done = subprocess.run(["git", "-C", str(self.ref.soul), "pull", "--ff-only"], capture_output=True,
                              text=True, stdin=subprocess.DEVNULL)
        if done.returncode and not self.ref.b("REQ-017"):
            print("soul-composer: pull is not a fast-forward (conflict?); nothing built: %s" % done.stderr.strip())
            return 1
        return self.ref.build_all()

    def push(self, host: str) -> int:
        ref, buf = self.ref, io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            if ref.b("REQ-018:bricks-only"):  # wrong: team.yaml and recipes/ stay behind
                tar.add(ref.soul / "bricks", arcname="bricks")
            else:
                tar.add(ref.soul, arcname=".", filter=lambda i: None if "/.git" in "/" + i.name else i)
        remote = _PUSH_IN_PLACE if ref.b("REQ-018") else _PUSH_RM_OLD if ref.b("REQ-018:rm-old") else _PUSH
        target = "backup" if ref.b("REQ-018:wrong-host") else host
        done = subprocess.run(["ssh", target, remote], input=buf.getvalue(), capture_output=True)
        if done.returncode:
            print("soul-composer: push to %s failed; its old bricks stay" % host)
            return 1
        return 0
