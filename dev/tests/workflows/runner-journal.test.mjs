// The runner's journal and pre-scan edges (workflow-engine Task 3), driven over stdio by a fake host.
import { test } from "node:test";
import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath, pathToFileURL } from "node:url";

const HERE = dirname(fileURLToPath(import.meta.url));
const REPO = join(HERE, "..", "..");
const MAIN = join(REPO, "workflows", "runner", "main.mjs");
const fixture = (name) => readFileSync(join(HERE, "fixtures", "scripts", name), "utf-8");
const META = "export const meta = { name: 'p', description: 'prescan' }\n";
const LOAD = () => ({ ok: true, script: "export const meta = { name: 'pause', description: 'p' }\nreturn 1" });
const journalOf = (runDir) => {
  const path = join(runDir, "journal.jsonl");
  return existsSync(path) ? readFileSync(path, "utf-8").split("\n").filter(Boolean).map(JSON.parse) : null;
};

/** One run of `script`; `stop(msg)` true sends an abort instead of answering that call. */
function run(script, { runDir = mkdtempSync(join(tmpdir(), "wf-rj-")), replay, stop = () => false, execArgv = [] } = {}) {
  const child = spawn(process.execPath, [...execArgv, MAIN], { stdio: ["pipe", "pipe", "pipe"] });
  const guard = setTimeout(() => child.kill("SIGKILL"), 10000);
  const seen = { spawns: 0, stderr: "", runDir };
  const send = (msg) => child.stdin.write(JSON.stringify(msg) + "\n");
  child.stderr.on("data", (d) => { seen.stderr += d; });
  send({ op: "run", script, runDir, replay });
  return new Promise((resolve) => {
    createInterface({ input: child.stdout }).on("line", (line) => {
      const msg = JSON.parse(line);
      if (msg.op === "spawn") seen.spawns++;
      if (msg.op === "done") seen.done = msg;
      else if (msg.id !== undefined && stop(msg)) send({ op: "abort" });
      else if (msg.op === "spawn") send({ id: msg.id, ok: true, result: { ok: true, text: "fine" } });
      else if (msg.op === "load") send({ id: msg.id, ok: true, result: LOAD() });
    });
    child.on("exit", (code) => {
      clearTimeout(guard);
      resolve(Object.assign(seen, { code, journal: journalOf(runDir) }));
    });
  });
}
const cleanup = (...runs) => runs.forEach((r) => rmSync(r.runDir, { recursive: true, force: true }));

test("a journal append that fails ends the run as failed before the next agent", async () => {
  const scratch = mkdtempSync(join(tmpdir(), "wf-rj-"));
  const preload = join(scratch, "enospc.mjs");
  writeFileSync(preload, [
    "import fs from 'node:fs';",
    "import { syncBuiltinESMExports } from 'node:module';",
    "const real = fs.appendFileSync;",
    "fs.appendFileSync = (path, ...rest) => {",
    "  if (!String(path).includes('journal.jsonl')) return real(path, ...rest);",
    "  throw Object.assign(new Error('ENOSPC: no space left on device'), { code: 'ENOSPC' });",
    "};",
    "syncBuiltinESMExports();",
  ].join("\n"));
  const seen = await run(fixture("two-agents.js"), { execArgv: ["--import", pathToFileURL(preload).href] });
  assert.deepEqual([seen.done?.status, seen.code, seen.spawns], ["failed", 1, 1], seen.stderr);
  assert.match(seen.done.error, /journal write failed: ENOSPC/);
  cleanup(seen, { runDir: scratch });
});

test("a replayed journal entry without text still counts as replayed", async () => {
  const first = await run(fixture("paused.js"));
  const path = join(first.runDir, "journal.jsonl");
  const stripped = first.journal.map(({ text: _text, ...entry }) => JSON.stringify(entry)).join("\n") + "\n";
  writeFileSync(path, stripped);
  const stopped = await run(fixture("paused.js"), { runDir: first.runDir, replay: path, stop: (m) => m.op === "load" });
  assert.equal(stopped.done?.status, "killed", stopped.stderr);
  assert.deepEqual(stopped.journal.map((e) => e.index), [0, 1]);
  cleanup(first);
});

test("a resume into another run dir keeps the replayed entries when stopped during its first live agent", async () => {
  const source = await run(fixture("two-agents.js"), { stop: (m) => m.op === "spawn" && m.req.index === 1 });
  assert.deepEqual(source.journal.map((e) => e.index), [0], source.stderr);
  const resumed = await run(fixture("two-agents.js"),
    { replay: join(source.runDir, "journal.jsonl"), stop: (m) => m.op === "spawn" });
  assert.deepEqual([resumed.done?.status, resumed.done?.replayedCount], ["killed", 1], resumed.stderr);
  assert.deepEqual(resumed.journal?.map((e) => e.index), [0]);
  cleanup(source, resumed);
});

test("a property named like a keyword does not hide a banned call from the pre-scan", async () => {
  const seen = await run(META + "await agent('a')\nconst x = args.in / Math.random()\nreturn x");
  assert.deepEqual([seen.done?.status, seen.done?.line, seen.spawns], ["refused", 3, 0], seen.stderr);
  cleanup(seen);
});

test("a regex after a comment line is not refused", async () => {
  const { prescan } = await import(pathToFileURL(join(REPO, "workflows", "runner", "prescan.mjs")).href);
  assert.doesNotThrow(() => prescan(META + "// filter text\nreturn /import/.test(args.t)"));
});
