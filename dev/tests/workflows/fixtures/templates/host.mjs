// A scripted fake host for the pattern templates: drives workflows/runner/main.mjs over stdio and
// answers spawn, gate and load the way the plugin would. No real agent, no network.
import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { createInterface } from "node:readline";
import { fileURLToPath } from "node:url";

const REPO = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "..", "..");
const MAIN = join(REPO, "workflows", "runner", "main.mjs");
export const TEMPLATES = join(REPO, "workflows", "templates");
export const NAMES = ["chain", "route", "parallel", "orchestrate", "evaluate",
  "adversarial-verify", "judge-panel", "loop-until-dry"];

export const template = (name) => readFileSync(join(TEMPLATES, `${name}.js`), "utf-8");
/** A successful agent answer; objects are sent as the JSON text a schema agent returns. */
export const ok = (value) => ({ ok: true, text: typeof value === "string" ? value : JSON.stringify(value) });

/** The saved-workflow lookup the plugin does: a template by name, or a refusal. */
function loadTemplate(ref) {
  try {
    return { ok: true, script: template(ref.name) };
  } catch {
    return { ok: false, message: `no workflow ${ref.name}` };
  }
}

/**
 * Run the template `name` with `args`. `answer(req)` replies to each spawn (default: "fine"),
 * `gate(msg)` to each gate (default: passes). Resolves with every spawn, gate and load plus the done line.
 */
export function runTemplate(name, args, host = {}) {
  const runDir = mkdtempSync(join(tmpdir(), "wf-templates-"));
  const child = spawn(process.execPath, [MAIN], { stdio: ["pipe", "pipe", "pipe"] });
  const guard = setTimeout(() => child.kill("SIGKILL"), 15000);
  const seen = { spawns: [], gates: [], loads: [], stderr: "" };
  const send = (msg) => child.stdin.write(JSON.stringify(msg) + "\n");
  child.stderr.on("data", (d) => { seen.stderr += d; });
  send({ op: "run", script: template(name), args, runDir });
  createInterface({ input: child.stdout }).on("line", async (line) => {
    const msg = JSON.parse(line);
    const reply = (result) => send({ id: msg.id, ok: true, result });
    if (msg.op === "spawn") { seen.spawns.push(msg.req); reply(await (host.answer ?? (() => ok("fine")))(msg.req)); }
    else if (msg.op === "gate") { seen.gates.push(msg); reply(host.gate ? host.gate(msg) : { ok: true, output: "" }); }
    else if (msg.op === "load") { seen.loads.push(msg.ref); reply(loadTemplate(msg.ref)); }
    else if (msg.op === "resume") reply({ ok: false, error: "templates never resume" });
    else if (msg.op === "done") seen.done = msg;
  });
  return new Promise((resolve) => child.on("exit", (code) => {
    clearTimeout(guard);
    rmSync(runDir, { recursive: true, force: true });
    resolve(Object.assign(seen, { code, labels: seen.spawns.map((r) => r.label) }));
  }));
}
