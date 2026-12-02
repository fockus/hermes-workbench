// The workflow runner (workflow-engine Task 3) driven over stdio by a scripted fake host.
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath, pathToFileURL } from "node:url";

const REPO = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const MAIN = join(REPO, "workflows", "runner", "main.mjs");
const FIXTURES = join(dirname(fileURLToPath(import.meta.url)), "fixtures", "scripts");
const fixture = (name) => readFileSync(join(FIXTURES, name), "utf-8");
const ok = (value) => ({ ok: true, text: typeof value === "string" ? value : JSON.stringify(value) });

/**
 * Run one script through runner/main.mjs. `answer(req)` replies to spawn, `resume(agent, prompt)`,
 * `gate(command)` and `load(ref)` to the other ops; `onMessage(msg, send)` sees every line first.
 * `extra.runDir` reuses a run directory; a runner still alive after `extra.killAfter` ms is killed.
 */
function runScript(script, host = {}, extra = {}) {
  const runDir = extra.runDir ?? mkdtempSync(join(tmpdir(), "wf-runner-"));
  const child = spawn(process.execPath, [MAIN], { stdio: ["pipe", "pipe", "pipe"] });
  const guard = setTimeout(() => child.kill("SIGKILL"), extra.killAfter ?? 15000);
  const seen = { spawns: [], resumes: [], gates: [], loads: [], aborts: [], progress: [], stderr: "" };
  const send = (msg) => child.stdin.write(JSON.stringify(msg) + "\n");
  child.stderr.on("data", (d) => { seen.stderr += d; });
  send({ op: "run", script, args: extra.args, runDir, ...extra.request });
  return new Promise((resolve) => {
    createInterface({ input: child.stdout }).on("line", async (line) => {
      const msg = JSON.parse(line);
      if (host.onMessage && (await host.onMessage(msg, send, child)) === "handled") return;
      const reply = (result) => send({ id: msg.id, ok: true, result });
      if (msg.op === "spawn") { seen.spawns.push(msg.req); reply(await (host.answer ?? (() => ok("fine")))(msg.req)); }
      else if (msg.op === "resume") { seen.resumes.push(msg); reply(await (host.resume ?? (() => ok("resumed")))(msg)); }
      else if (msg.op === "gate") { seen.gates.push(msg); reply(host.gate ? host.gate(msg) : { ok: true, output: "" }); }
      else if (msg.op === "load") { seen.loads.push(msg.ref); reply(host.load(msg.ref)); }
      else if (msg.op === "abort") seen.aborts.push(msg.agent);
      else if (msg.op === "progress") seen.progress.push(...msg.entries);
      else if (msg.op === "done") seen.done = msg;
    });
    child.on("exit", (code) => {
      clearTimeout(guard);
      const path = join(runDir, "journal.jsonl");
      const lines = existsSync(path) && statSync(path).isFile() ? readFileSync(path, "utf-8").split("\n") : null;
      seen.journal = lines?.filter(Boolean).map(JSON.parse) ?? null;
      resolve(Object.assign(seen, { code, runDir }));
    });
  });
}
const cleanup = (seen) => rmSync(seen.runDir, { recursive: true, force: true });
const META = "export const meta = { name: 'p', description: 'prescan' }\n";

test("the canonical Claude Code review-changes script runs to completion", async () => {
  const answers = {
    "review:bugs": ok({ findings: [{ title: "t1", file: "a.py" }] }),
    "review:perf": ok({ findings: [{ title: "t2", file: "b.py" }] }),
    "verify:a.py": ok({ isReal: true }), "verify:b.py": ok({ isReal: false }),
  };
  const seen = await runScript(fixture("review-changes.js"), { answer: (req) => answers[req.label] });
  assert.deepEqual([seen.done?.status, seen.code], ["completed", 0], seen.done?.error ?? seen.stderr);
  assert.deepEqual(seen.done.value.confirmed.map((f) => f.file), ["a.py"]);
  assert.deepEqual(seen.spawns.map((r) => r.label).sort(), Object.keys(answers).sort());
  assert.equal(seen.spawns.find((r) => r.label === "review:bugs").schema.required[0], "findings");
  assert.equal(seen.journal.length, 4);
  for (const entry of seen.journal) assert.deepEqual(Object.keys(entry).sort(), ["index", "key", "ok", "text"]);
  assert.ok(seen.progress.some((e) => e.type === "workflow_agent" && e.state === "done"));
  cleanup(seen);
});

const COMPAT = {
  "fan-out-audit.js": (req) => (req.label === "discover" ? ok("src/a.ts\nsrc/b.ts") : ok("none")),
  "structured-findings.js": (req) => (req.label.startsWith("review:")
    ? ok({ findings: [{ title: `t-${req.label}`, file: `${req.label}.ts` }] }) : ok({ isReal: true })),
  "review-panel.js": () => ok("looks fine"),
  "gated-fix.js": () => ok("fixed"),
};

for (const [name, answer] of Object.entries(COMPAT)) {
  test(`the pi compat example ${name} runs to completion`, async () => {
    const seen = await runScript(fixture(join("compat", name)), { answer });
    assert.equal(seen.done?.status, "completed", seen.done?.error ?? seen.stderr);
    assert.ok(seen.spawns.length > 0);
    cleanup(seen);
  });
}

test("a nested workflow() resolves through loadWorkflow", async () => {
  const sources = { doubler: fixture("doubler.js"), "count-child": fixture("compat/count-child.js") };
  const load = (ref) => (sources[ref.name] ? { ok: true, script: sources[ref.name] } : { ok: false, message: "unknown" });
  const seen = await runScript(fixture("nested-parent.js"), { load }, { args: { n: 2 } });
  assert.equal(seen.done?.status, "completed", seen.done?.error);
  assert.deepEqual(seen.loads, [{ name: "doubler" }]);
  assert.equal(seen.done.value.child.doubled, 4);
  const compose = await runScript(fixture("compat/compose.js"), {
    load, answer: (req) => (req.label === "scan" ? ok({ files: ["a", "b", "c"] }) : ok("a lot")) });
  assert.equal(compose.done?.status, "completed", compose.done?.error);
  assert.equal(compose.done.value.count, 3);
  cleanup(seen);
  cleanup(compose);
});

test("a Date.now call after the first agent is refused before any spawn, with its line", async () => {
  const seen = await runScript(fixture("date-after-agent.js"));
  assert.deepEqual([seen.done?.status, seen.done?.line, seen.spawns, seen.code], ["refused", 4, [], 1]);
  assert.match(seen.done.error, /Date\.now.*line 4/);
  cleanup(seen);
});

test("a refused nested workflow and an unknown agent option name fail before any spawn", async () => {
  const bad = "export const meta = { name: 'bad', description: 'd' }\nreturn Math.random()";
  const seen = await runScript(fixture("nested-parent.js"), { load: () => ({ ok: true, script: bad }) }, { args: { n: 1 } });
  assert.deepEqual([seen.done?.status, seen.spawns], ["failed", []]);
  assert.match(seen.done.error, /Math\.random.*line 2/);
  const unknown = await runScript(fixture("unknown-option.js"));
  assert.deepEqual([unknown.done?.status, unknown.spawns], ["failed", []]);
  assert.match(unknown.done.error, /temperature is not a recognised option/);
  cleanup(seen);
  cleanup(unknown);
});

test("every agent option reaches the host unchanged, model prefix included", async () => {
  const seen = await runScript(fixture("all-options.js"), { answer: () => ok({ ok: true }) });
  assert.equal(seen.done?.status, "completed", seen.done?.error);
  const [req] = seen.spawns;
  assert.deepEqual([req.model, req.effort, req.agentType, req.isolation, req.gate, req.phaseTitle],
    ["codex:gpt-5.6-sol", "high", "mb-reviewer", "worktree", "true", "P"]);
  assert.deepEqual(req.schema.required, ["ok"]);
  assert.deepEqual(seen.gates.map((g) => [g.command, g.agent]), [["true", req.agentId]]);
  assert.deepEqual(seen.resumes.map((r) => [r.agent, r.prompt]), [[req.agentId, "continue please"]]);
  assert.deepEqual([seen.done.value.first, seen.done.value.total], [{ ok: true }, null]);
  cleanup(seen);
});

test("a run budget sets budget.total and remaining()", async () => {
  const seen = await runScript(fixture("all-options.js"), { answer: () => ({ ...ok({ ok: true }), outputTokens: 40 }) },
    { request: { budget: 500 } });
  assert.equal(seen.done?.status, "completed", seen.done?.error);
  assert.deepEqual([seen.done.value.total, seen.done.value.spent, seen.done.value.left], [500, 40, 460]);
  const own = await runScript(META + "const budget = 7\nreturn budget", {}, { request: { budget: 500 } });
  assert.equal(own.done?.value, 7, own.done?.error ?? "a script's own budget variable broke the run budget");
  cleanup(seen);
  cleanup(own);
});

test("an abort or a closed stdin ends the process with a partial journal", async () => {
  const seen = await runScript(fixture("two-agents.js"), {
    onMessage: (msg, send) => (msg.op === "spawn" && msg.req.label === "b1" ? (send({ op: "abort" }), "handled") : undefined),
  });
  assert.deepEqual([seen.done?.status, seen.code, seen.aborts], ["killed", 2, ["wf-agent-1"]]);
  assert.deepEqual(seen.journal.map((e) => [e.index, e.ok]), [[0, true]]);
  // stdin closing stops the run too, so a dead plugin leaves no runner behind.
  const closed = await runScript(fixture("two-agents.js"), {
    onMessage: (msg, _send, child) => (msg.op === "spawn" ? (child.stdin.end(), "handled") : undefined),
  });
  assert.deepEqual([closed.done?.status, closed.aborts], ["killed", ["wf-agent-0"]]);
  [seen, closed].forEach(cleanup);
});

test("the runner starts in under 1 s", async () => {
  const started = performance.now();
  const seen = await runScript("export const meta = { name: 'q', description: 'quick' }\nreturn 1");
  assert.equal(seen.done?.value, 1);
  assert.ok(performance.now() - started < 1000, `took ${performance.now() - started} ms`);
  cleanup(seen);
});

test("the stdio host implements every WorkflowHost method and checks a gate carried on a spawn reply", async () => {
  const { createStdioHost } = await import(pathToFileURL(join(REPO, "workflows", "runner", "host.mjs")).href);
  const hostFor = (result) => createStdioHost({ call: async () => result, notify: () => {} }, { prescan: () => {} });
  for (const method of ["spawnAgent", "abortAgent", "resumeAgent", "runGate", "loadWorkflow"]) {
    assert.equal(typeof hostFor({})[method], "function", method);
  }
  assert.equal((await hostFor({ ok: true, text: "x", gate: { ok: "false" } }).spawnAgent({ prompt: "p" })).ok, false);
  assert.deepEqual((await hostFor({ ok: true, gate: { ok: false } }).spawnAgent({})).gate, { ok: false, output: "" });
  assert.equal("gate" in (await hostFor({ ok: true, text: "x" }).resumeAgent("wf-agent-0", "p")), false);
});

const REFUSED = [
  ["Date.now", "await agent('a')\nconst t = Date.now()", 3],
  ["Math.random", "const r = Math.random()", 2],
  ["new Date()", "await agent('a')\nawait agent('b')\nconst d = new Date()", 4],
  ["require", "const fs = require('fs')", 2],
  ["import", "await agent('a')\nconst m = await import('node:fs')", 3],
  ["eval", "await agent('a')\nconst v = eval('1 + 1')", 3],
  ["a parse error", "await agent('a')\nconst = 5", 3],
];

test("the pre-scan refuses each banned construct with its line, strings and comments aside", async () => {
  const { prescan, Refusal } = await import(pathToFileURL(join(REPO, "workflows", "runner", "prescan.mjs")).href);
  for (const [what, body, line] of REFUSED) {
    assert.throws(() => prescan(META + body), (e) => e instanceof Refusal && e.line === line, what);
  }
  assert.throws(() => prescan("await agent('a')\nreturn 1"), Refusal, "a script without meta was accepted");
  const clean = META + "// Date.now() and require('x') in a comment\nconst s = 'eval( import Math.random'\n"
    + "const t = `import ${args.x} new Date()`\n/* new Date() */\nconst d = new Date(0)\nreturn s + t + d.getTime()";
  assert.doesNotThrow(() => prescan(clean));
  assert.throws(() => prescan(META + "const t = `${Date.now()}`"), (e) => e.line === 2, "code inside ${} is code");
  assert.throws(() => prescan(META + "const x = \"1.0\" / Math.random()"), Refusal, "division after a string");
  assert.throws(() => prescan(META + "const x = `1` / Math.random()"), Refusal, "division after a template");
  assert.doesNotThrow(() => prescan(META + "const d = new Date(\"2026-01-01\")\nreturn d.getTime()"));
  assert.doesNotThrow(() => prescan(META + "return /import/.test(args.text)"), "a regex after return");
});

test("a failing gate hands the fix back and verifies it separately", async () => {
  const seen = await runScript(fixture(join("compat", "gated-fix.js")),
    { answer: () => ok("fixed"), gate: () => ({ ok: false, output: "FAIL" }) });
  assert.equal(seen.done?.status, "completed", seen.done?.error ?? seen.stderr);
  assert.deepEqual([seen.spawns.map((r) => r.label), seen.resumes.length, seen.gates.length, seen.done.value.passed],
    [["fix", "verify"], 1, 2, false]);
  cleanup(seen);
});

test("a journal replays its prefix on resume, and a resume stopped during its replay keeps it", async () => {
  const load = () => ({ ok: true, script: "export const meta = { name: 'pause', description: 'p' }\nreturn 1" });
  const first = await runScript(fixture("paused.js"), { load });
  const fresh = await runScript(fixture("paused.js"), { load }, { request: { replay: join(first.runDir, "journal.jsonl") } });
  assert.deepEqual([fresh.done?.status, fresh.spawns, fresh.done?.replayedCount, fresh.journal.length], ["completed", [], 2, 2]);
  const request = { runDir: first.runDir, request: { replay: join(first.runDir, "journal.jsonl") } };
  for (const attempt of [1, 2]) {
    const stopped = await runScript(fixture("paused.js"),
      { onMessage: (msg, send) => (msg.op === "load" ? (send({ op: "abort" }), "handled") : undefined) }, request);
    assert.equal(stopped.done?.status, "killed", `attempt ${attempt}`);
    assert.deepEqual(stopped.journal.map((e) => e.index), [0, 1], `attempt ${attempt}`);
  }
  const again = await runScript(fixture("paused.js"), { load }, request);
  assert.equal(again.done?.status, "completed", again.done?.error);
  assert.deepEqual(again.spawns, []);
  cleanup(first);
  cleanup(fresh);
});

test("the journal is recreated with mode 0600, and one that cannot be fails the run with a done line", async () => {
  const runDir = mkdtempSync(join(tmpdir(), "wf-runner-"));
  writeFileSync(join(runDir, "journal.jsonl"), "", { mode: 0o644 });
  const seen = await runScript(fixture("two-agents.js"), {}, { runDir });
  assert.equal(seen.journal.length, 2);
  assert.equal(statSync(join(runDir, "journal.jsonl")).mode & 0o777, 0o600);
  rmSync(join(runDir, "journal.jsonl"));
  for (const name of ["journal.jsonl", "journal.jsonl.part"]) mkdirSync(join(runDir, name, "x"), { recursive: true });
  const blocked = await runScript(fixture("two-agents.js"), {}, { runDir, killAfter: 5000 });
  assert.deepEqual([blocked.done?.status, blocked.code, blocked.spawns.length], ["failed", 1, 0], blocked.stderr);
  cleanup(seen);
});

test("a skip by agent id reaches a resumed agent", async () => {
  let held = null;
  const seen = await runScript(fixture("all-options.js"), {
    answer: () => ok({ ok: true }),
    onMessage: (msg, send) => {
      if (msg.op === "resume") {
        held = { id: msg.id, timer: setTimeout(() => send({ id: msg.id, ok: true, result: ok("resumed") }), 1500) };
        send({ op: "skip", agent: msg.agent });
        return "handled";
      }
      if (msg.op === "abort" && held) {
        clearTimeout(held.timer);
        send({ id: held.id, ok: false, error: "stopped" });
      }
      return undefined;
    },
  });
  assert.equal(seen.done?.status, "completed", seen.done?.error);
  assert.deepEqual([seen.aborts, seen.done.value.again], [["wf-agent-0"], null]);
  cleanup(seen);
});

test("a host line that is not a JSON object fails the run instead of hanging it", async () => {
  const seen = await runScript(fixture("two-agents.js"), {
    onMessage: (msg, _send, child) => (msg.op === "spawn"
      ? (child.stdin.write(`{"id": ${msg.id}, "ok": true, "result": {"ok": true, "text": NaN}}\n`), "handled") : undefined),
  }, { killAfter: 5000 });
  assert.deepEqual([seen.done?.status, seen.code], ["failed", 1], seen.stderr);
  assert.match(seen.done.error, /not a JSON object/);
  const { createBridge } = await import(pathToFileURL(join(REPO, "workflows", "runner", "bridge.mjs")).href);
  const errors = [];
  const bridge = createBridge(() => {}, () => {}, (message) => errors.push(message));
  const calls = [bridge.call("spawn", {}), bridge.call("gate", {})];
  bridge.receive("5");
  for (const call of calls) await assert.rejects(call, /not a JSON object/);
  assert.equal(errors.length, 1);
  cleanup(seen);
});

test("a signal after the run finished exits even while the done line is blocked", { skip: process.platform === "linux"
  && "stdout pipe writes are synchronous on Linux, so the event loop cannot see the signal" }, async () => {
  const runDir = mkdtempSync(join(tmpdir(), "wf-runner-"));
  const child = spawn(process.execPath, [MAIN], { stdio: ["pipe", "pipe", "pipe"] });
  child.stdin.write(JSON.stringify({ op: "run", script: META + "return 'x'.repeat(400000)", runDir }) + "\n");
  const exited = new Promise((resolve) => child.on("exit", (code, signal) => resolve(code ?? signal)));
  const after = (ms, value) => new Promise((resolve) => setTimeout(() => resolve(value), ms));
  await after(800);
  child.kill("SIGTERM");
  const code = await Promise.race([exited, after(2000, "still running")]);
  child.kill("SIGKILL");
  assert.equal(code, 2);
  rmSync(runDir, { recursive: true, force: true });
});
