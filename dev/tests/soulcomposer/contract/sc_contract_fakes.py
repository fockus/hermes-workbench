"""External boundaries of the soul-composer checkers as fakes first on PATH: ``hermes`` (profile create,
remote ``soul build``) and ``ssh``/``scp``/``rsync`` into a fake remote HOME. Every call is logged to
``$SC_FAKE_ROOT/calls.jsonl``; ``$SC_FAKE_ROOT/ssh.drop`` makes the first transfer lose its connection
halfway (the remote command gets half of its stdin, a copy gets half of its files) and every later call
fail; ``$SC_FAKE_ROOT/build.fail`` makes ``hermes soul build`` exit 1. No fake reaches a network or a real Hermes."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_COMMON = r'''
import json, os, shutil, subprocess, sys
ROOT = os.environ["SC_FAKE_ROOT"]
REMOTE = os.path.join(ROOT, "remote")
DROP, DROPPED = os.path.join(ROOT, "ssh.drop"), os.path.join(ROOT, "ssh.dropped")

def log(tool, argv, **extra):
    with open(os.path.join(ROOT, "calls.jsonl"), "a") as fh:
        fh.write(json.dumps({"tool": tool, "argv": argv, "home": os.environ.get("HOME", ""), **extra}) + "\n")

def parse(argv, valued):
    opts, i = {"o": [], "S": None, "O": None, "M": False, "e": None}, 0
    while i < len(argv):
        a = argv[i]
        if a == "--":
            i += 1
            break
        if a.startswith("--"):
            if "=" not in a and a in ("--rsh",):
                opts["e"] = argv[i + 1]; i += 1
            elif a.startswith("--rsh="):
                opts["e"] = a.split("=", 1)[1]
            opts.setdefault("long", []).append(a)
            i += 1
            continue
        if not a.startswith("-") or a == "-":
            break
        flags, j = a[1:], 0
        while j < len(flags):
            c = flags[j]
            if c in valued:
                v = flags[j + 1:] or (argv[i + 1] if i + 1 < len(argv) else "")
                if not flags[j + 1:]:
                    i += 1
                if c == "o":
                    opts["o"].append(v)
                elif c in "SOe":
                    opts[c] = v
                break
            if c == "M":
                opts["M"] = True
            j += 1
        i += 1
    for o in opts["o"]:
        key, _, val = o.replace("=", " ", 1).partition(" ")
        if key.lower() == "controlpath":
            opts["S"] = val.strip()
        if key.lower() == "controlmaster" and val.strip().lower() in ("yes", "auto", "autoask"):
            opts["M"] = True
    return opts, argv[i:]

def remote_path(spec):
    path = spec.split(":", 1)[1] or "."
    if path.startswith("~/") or path == "~":
        path = path[2:]
    return path if os.path.isabs(path) else os.path.join(REMOTE, path)

def dropping():
    return os.path.exists(DROP) and not os.path.exists(DROPPED)

def files_of(src):
    if os.path.isfile(src):
        return [(src, os.path.basename(src))]
    out = []
    for base, _dirs, names in os.walk(src):
        for n in sorted(names):
            full = os.path.join(base, n)
            out.append((full, os.path.relpath(full, src)))
    return sorted(out)

def copy(pairs, dest, limit=None):
    for k, (src, rel) in enumerate(pairs):
        if limit is not None and k >= limit:
            return
        target = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(src, target)
'''

_SSH = r'''
argv = sys.argv[1:]
opts, rest = parse(argv, set("BbcDEeFIiJLlmOoPpQRSWw"))
log("ssh", argv, control_path=opts["S"], master=opts["M"], ctl=bool(opts["O"]))
if opts["O"]:
    sys.exit(0)
if os.path.exists(DROPPED):
    sys.exit(255)
command = " ".join(rest[1:])
if not command:
    sys.exit(0)
data = b"" if os.isatty(0) else sys.stdin.buffer.read()
drop = dropping() and bool(data)
if drop:
    data = data[: len(data) // 2]
env = dict(os.environ, HOME=REMOTE)
rc = subprocess.run(["bash", "-c", command], input=data, env=env, cwd=REMOTE).returncode
if drop:
    open(DROPPED, "w").close()
    sys.exit(255)
sys.exit(rc)
'''

_COPY = r'''
TOOL = os.path.basename(sys.argv[0])
argv = sys.argv[1:]
opts, rest = parse(argv, set("cFiJloPSDX") if TOOL == "scp" else set("eBfTM"))
if opts["e"]:
    sub, _ = parse(opts["e"].split()[1:], set("BbcDEeFIiJLlmOoPpQRSWw"))
    opts["S"], opts["M"] = sub["S"], sub["M"]
log(TOOL, argv, control_path=opts["S"], master=opts["M"], ctl=False)
if os.path.exists(DROPPED) or len(rest) < 2 or ":" not in rest[-1]:
    sys.exit(255 if os.path.exists(DROPPED) else 2)
dest = remote_path(rest[-1])
pairs = []
for src in rest[:-1]:
    contents = TOOL == "rsync" and src.endswith("/")
    if os.path.isdir(src) and not contents and (TOOL == "rsync" or os.path.isdir(dest)):
        pairs += [(f, os.path.join(os.path.basename(src.rstrip("/")), r)) for f, r in files_of(src)]
    else:
        pairs += files_of(src)
if TOOL == "rsync" and "--delete" in opts.get("long", []) and os.path.isdir(dest):
    keep = {r for _, r in pairs}
    for f, r in files_of(dest):
        if r not in keep:
            os.unlink(f)
drop = dropping()
copy(pairs, dest, len(pairs) // 2 if drop else None)
if drop:
    open(DROPPED, "w").close()
    sys.exit(255)
sys.exit(0)
'''

_HERMES = r'''
argv = sys.argv[1:]
log("hermes", argv)
args = list(argv)
while args[:1] in (["-p"], ["--profile"]):
    args = args[2:]
if args[:2] == ["soul", "build"] and os.path.exists(os.path.join(ROOT, "build.fail")):
    sys.exit(1)
rest = args[2:] if args[:2] == ["profile", "create"] else []
names = [a for k, a in enumerate(rest) if not a.startswith("-") and (k == 0 or rest[k - 1] not in ("--clone-from", "--description"))]
if names:
    name = names[0]
    root = os.path.join(os.environ["HOME"], ".hermes")
    target = os.path.join(root, "profiles", name)
    if os.path.exists(target):
        print("profile exists", file=sys.stderr)
        sys.exit(1)
    os.makedirs(target)
    cloned = any(a in ("--clone", "--clone-all") or a.startswith("--clone-from") for a in args)
    source = os.environ.get("HERMES_HOME") or root
    for rel in ("config.yaml", "SOUL.md"):
        if cloned and os.path.isfile(os.path.join(source, rel)):
            shutil.copy2(os.path.join(source, rel), os.path.join(target, rel))
    if not cloned:
        with open(os.path.join(target, "config.yaml"), "w") as fh:
            fh.write("model: fresh\n")
sys.exit(0)
'''


def install(bin_dir: Path) -> None:
    head = "#!%s -I\n" % sys.executable
    for name, body in (("ssh", _SSH), ("scp", _COPY), ("rsync", _COPY), ("hermes", _HERMES)):
        path = bin_dir / name
        path.write_text(head + _COMMON + body, encoding="utf-8")
        path.chmod(0o755)


def calls(root: Path, *tools: str) -> list[dict]:
    log = root / "calls.jsonl"
    if not log.is_file():
        return []
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
    return [r for r in rows if not tools or r["tool"] in tools]


def connections(root: Path) -> int:
    """SSH connections opened: every transport call except control commands and ControlMaster reuse."""
    masters, count = set(), 0
    for call in calls(root, "ssh", "scp", "rsync"):
        if call.get("ctl"):
            continue
        path = call.get("control_path")
        if path and path in masters:
            continue
        count += 1
        if path and call.get("master"):
            masters.add(path)
    return count


def fake_create_profile(env, monkeypatch) -> None:
    """In-process seam twin of the fake CLI: ``hermes_cli.profiles.create_profile`` logs and creates."""
    try:
        import hermes_cli.profiles as profiles
    except ImportError:
        return

    def create_profile(name, clone_from=None, clone_all=False, clone_config=False, **kw):
        log = Path(os.environ["SC_FAKE_ROOT"]) / "calls.jsonl"
        cloned = bool(clone_from or clone_all or clone_config)
        flag = ["--clone-all"] if clone_all else ["--clone"] if cloned else []
        with log.open("a") as fh:
            fh.write(json.dumps({"tool": "create_profile", "argv": [name] + flag,
                                 "home": os.environ.get("HOME", "")}) + "\n")
        target = env.profile(name)
        target.mkdir(parents=True)
        for rel in ("config.yaml", "SOUL.md"):
            src = env.hermes / rel
            if cloned and src.is_file():
                (target / rel).write_bytes(src.read_bytes())
        if not cloned:
            (target / "config.yaml").write_text("model: fresh\n", encoding="utf-8")
        return target

    monkeypatch.setattr(profiles, "create_profile", create_profile)
