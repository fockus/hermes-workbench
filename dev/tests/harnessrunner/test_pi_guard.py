"""Pi's guard extension `pi-guard.ts` (Task 14: REQ-006, REQ-010) run for real in node behind a stub `pi.on`: it
blocks a tool call against the rules `guard.native_args` writes and records each bash shell's group (`pi-groups`)."""

import json
import os
import subprocess
from pathlib import Path

from hr_steps import NODE, needs_node

from harnessrunner import guard

GUARD_TS = Path(guard.__file__).with_name("guard") / "pi-guard.ts"


GUARD_DRIVER = """
const [guardPath, rulesPath, cwd, eventsJson] = process.argv.slice(2);
const handlers = {};
const flags = {};
const pi = {
  on: (name, fn) => { handlers[name] = fn; },
  registerFlag: (name) => { flags[name] = true; },
  getFlag: (name) => (name === "hr-guard-rules" && flags[name] ? rulesPath : undefined),
};
const mod = await import(guardPath);
mod.default(pi);
const out = [];
for (const event of JSON.parse(eventsJson)) {
  out.push((await handlers["tool_call"]({ type: "tool_call", toolCallId: "c", ...event }, { cwd })) ?? null);
}
console.log(JSON.stringify(out));
"""


def run_guard(tmp_path: Path, rules: Path, events: list[dict]) -> list:
    driver = tmp_path / "driver.mjs"
    driver.write_text(GUARD_DRIVER)
    proc = subprocess.run([NODE, "--experimental-strip-types", "--no-warnings", str(driver), str(GUARD_TS),
                           str(rules), str(tmp_path / "project"), json.dumps(events)],
                          capture_output=True, text=True, timeout=60, env={"PATH": os.environ["PATH"]})
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def blocked(decision) -> bool:
    return bool(decision) and decision.get("block") is True and bool(decision.get("reason"))


@needs_node
def test_pi_guard_blocks_push_protected_write_and_secret_read_and_allows_a_read(tmp_path):
    writer = tmp_path / "writer"
    writer.mkdir()
    guard.native_args("pi", False, guard.SECRETS + ("docs/frozen/**",), writer)

    push, env_write, frozen, source, read, secret = run_guard(tmp_path, writer / "guard-rules.json", [
        {"toolName": "bash", "input": {"command": "git  push origin main"}},
        {"toolName": "write", "input": {"path": ".env.local", "content": "x"}},
        {"toolName": "edit", "input": {"path": str(tmp_path / "project/docs/frozen/a.md"), "edits": []}},
        {"toolName": "write", "input": {"path": "src/app.py", "content": "x"}},
        {"toolName": "read", "input": {"path": "README.md"}},
        {"toolName": "read", "input": {"path": "conf/.env"}},
    ])

    assert blocked(push) and blocked(env_write) and blocked(frozen) and blocked(secret)
    assert source is None and read is None


@needs_node
def test_pi_guard_read_only_blocks_every_write_and_keeps_reads(tmp_path):
    reader = tmp_path / "reader"
    reader.mkdir()
    guard.native_args("pi", True, guard.SECRETS, reader)

    write, read, ls = run_guard(tmp_path, reader / "guard-rules.json", [
        {"toolName": "write", "input": {"path": "notes.txt", "content": "x"}},
        {"toolName": "read", "input": {"path": "README.md"}},
        {"toolName": "ls", "input": {"path": "."}},
    ])

    assert blocked(write) and read is None and ls is None


@needs_node
def test_pi_guard_blocks_every_tool_when_its_rules_cannot_be_read(tmp_path):
    broken = tmp_path / "guard-rules.json"
    broken.write_text("{not json")

    missing, garbled = (run_guard(tmp_path, tmp_path / "absent.json",
                                  [{"toolName": "read", "input": {"path": "README.md"}}])[0],
                        run_guard(tmp_path, broken, [{"toolName": "read", "input": {"path": "README.md"}}])[0])

    assert blocked(missing) and blocked(garbled)


def rewrite_bash(tmp_path: Path, rules: Path, command: str) -> list:
    """The guard's decision on a bash call and the command it lets run."""
    driver = tmp_path / "mutate.mjs"
    driver.write_text(GUARD_DRIVER.split("const out")[0] + "const event = { type: 'tool_call', toolName: 'bash', "
                      "input: { command: %s } };\nconst decision = await handlers.tool_call(event, { cwd });\n"
                      "console.log(JSON.stringify([decision ?? null, event.input.command]));\n" % json.dumps(command))
    proc = subprocess.run([NODE, "--experimental-strip-types", "--no-warnings", str(driver), str(GUARD_TS),
                           str(rules), str(tmp_path), "[]"],
                          capture_output=True, text=True, timeout=60, env={"PATH": os.environ["PATH"]})
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


@needs_node
def test_pi_guard_bash_call_does_not_run_when_its_group_cannot_be_recorded(tmp_path):
    step = tmp_path / "step"
    step.mkdir()
    rules = Path(guard.native_args("pi", False, guard.SECRETS, step)[-1])
    rules.write_text(json.dumps({**json.loads(rules.read_text()), "groups": str(tmp_path / "gone" / "pi-groups")}))
    marker = tmp_path / "ran"

    _, command = rewrite_bash(tmp_path, rules, "touch %s" % marker)
    shell = subprocess.run(["/bin/bash", "-c", command], capture_output=True, text=True, timeout=30)

    assert shell.returncode != 0 and not marker.exists()


@needs_node
def test_pi_guard_records_each_bash_shell_group_so_the_runner_can_end_it(tmp_path):
    step = tmp_path / "step"
    step.mkdir()
    groups = step / guard.PI_GROUPS
    groups.write_text("4242\n")  # left by an earlier run of the same task: never killed again
    guard.native_args("pi", False, guard.SECRETS, step)
    assert not groups.exists()
    decision, command = rewrite_bash(tmp_path, step / "guard-rules.json", "echo hi")

    shell = subprocess.Popen(["/bin/sh", "-c", command], stdout=subprocess.PIPE, text=True, start_new_session=True)

    assert decision is None and shell.communicate(timeout=30)[0] == "hi\n"
    assert groups.read_text().split() == [str(shell.pid)]


@needs_node
def test_pi_guard_blocks_a_write_outside_the_step_tree_and_keeps_writes_inside(tmp_path):
    step = tmp_path / "step"
    step.mkdir()
    (tmp_path / "project" / "src").mkdir(parents=True)
    (tmp_path / "main").mkdir()
    (tmp_path / "project" / "out").symlink_to(tmp_path / "main")  # a link from the worktree to the main checkout
    guard.native_args("pi", False, guard.SECRETS, step)

    *outside, inside, at_inside = run_guard(tmp_path, step / "guard-rules.json", [
        {"toolName": "write", "input": {"path": str(tmp_path / "main" / "src" / "app.py"), "content": "x"}},
        {"toolName": "edit", "input": {"path": "../main/app.py", "edits": []}},
        {"toolName": "write", "input": {"path": "~/notes.txt", "content": "x"}},
        {"toolName": "write", "input": {"path": "out/app.py", "content": "x"}},
        {"toolName": "write", "input": {"path": "src/app.py", "content": "x"}},
        {"toolName": "edit", "input": {"path": "@src/app.py", "edits": []}},
    ])

    assert all(blocked(d) and "outside" in d["reason"] for d in outside)
    assert inside is None and at_inside is None


@needs_node
def test_pi_guard_blocks_a_recursive_grep_unless_its_glob_cannot_match_a_secret(tmp_path):
    step = tmp_path / "step"
    step.mkdir()
    (tmp_path / "project" / "src").mkdir(parents=True)
    (tmp_path / "project" / "README.md").write_text("x")
    guard.native_args("pi", False, guard.SECRETS, step)

    grep = lambda **input: {"toolName": "grep", "input": {"pattern": "API_KEY", **input}}  # noqa: E731
    # `*.py` can match `.env.py` and `id_rsa.py` (`.env*`, `id_rsa*`), and Pi's grep searches hidden files
    denied = [grep(), grep(path="."), grep(path="src"), grep(path=".", glob="*.json"), grep(glob="!*.py"),
              grep(glob="**/.env*"), grep(glob="*"), grep(glob="*.py"), grep(glob="*.{ts,tsx}"),
              grep(path=".", glob="\\.env")]  # ripgrep reads `\.` as an escaped `.`: it matches `.env`
    allowed = [grep(glob="test_*.py"), grep(path="src", glob="**/test_*.py"), grep(glob="{test,conftest}*.py"),
               grep(path="README.md")]

    decisions = run_guard(tmp_path, step / "guard-rules.json", denied + allowed)

    assert all(blocked(d) and "secret" in d["reason"] for d in decisions[:len(denied)])
    assert decisions[len(denied):] == [None] * len(allowed)
