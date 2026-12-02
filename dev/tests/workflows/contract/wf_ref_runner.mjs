// Reference runner of the contract-checker unit tests: a test double copied to <root>/runner/main.mjs of
// the reference plugin, never product code. One JSON request on stdin, then bridge replies; it writes
// {op: spawn|resume|gate|load|progress|journal|done} lines on stdout. `broken` names the requirement
// this instance violates.
import vm from "node:vm";
import readline from "node:readline";
import { createHash } from "node:crypto";
import { CAPS } from "../vendor/pi-subagents/runtime.js";

const out = (msg) => process.stdout.write(JSON.stringify(msg) + "\n");
const pending = new Map();
let request = null;
let nextId = 1;
const call = (op, payload) => new Promise((resolve) => {
  const id = nextId++;
  pending.set(id, resolve);
  out({ op, id, ...payload });
});

class Refused extends Error {}
class CapError extends Error {}
const ALLOWED = new Set(["label", "phase", "schema", "model", "effort", "isolation", "agentType", "gate", "resume"]);
const BANNED = [[/\bDate\.now\b/, "Date.now"], [/\bMath\.random\b/, "Math.random"],
  [/\bnew\s+Date\s*\(\s*\)/, "argless new Date"], [/\brequire\s*\(/, "require"], [/\bimport\b/, "import"],
  [/\beval\s*\(/, "eval"]];

const broken = (req) => request.broken.includes(req);
const state = { count: 0, index: 0, spent: 0, dropped: 0, phase: null, replay: true, nested: 0 };
let slots = 0;
const waiters = [];
const acquire = () => (slots < request.concurrency ? (slots++, Promise.resolve())
  : new Promise((resolve) => waiters.push(resolve)));
const release = () => (waiters.length ? waiters.shift()() : slots--);

function prescan(src) {
  if (broken("REQ-003")) return;
  src.split("\n").forEach((line, i) => {
    for (const [re, name] of BANNED) if (re.test(line)) throw new Refused(`refused: ${name} at line ${i + 1}`);
  });
}

function compile(src) {
  if (src.length > CAPS.scriptBytes) throw new Refused(`refused: the script is over ${CAPS.scriptBytes} bytes`);
  prescan(src);
  const m = /^\s*export\s+const\s+meta\s*=\s*/m.exec(src);
  if (!m) throw new Refused("refused: no meta block at line 1");
  let depth = 0, end = m.index + m[0].length;
  for (; end < src.length; end++) {
    if (src[end] === "{") depth++;
    else if (src[end] === "}" && --depth === 0) { end++; break; }
  }
  const meta = vm.runInNewContext("(" + src.slice(m.index + m[0].length, end) + ")", {});
  const body = src.slice(0, m.index) + src.slice(m.index, end).replace(/[^\n]/g, " ") + src.slice(end);
  try {
    return { meta, code: new vm.Script("(async () => {" + body + "\n})()", { filename: "workflow.js" }) };
  } catch (e) {
    const line = /workflow\.js:(\d+)/.exec(e.stack || "");
    throw new Refused(`refused: syntax error at line ${line ? line[1] : "?"}: ${e.message}`);
  }
}

const hash = (value) => createHash("sha256").update(JSON.stringify(value)).digest("hex").slice(0, 16);
const decode = (text, opts) => {
  if (!opts.schema || broken("REQ-001")) return text;
  try { return JSON.parse(text); } catch { return null; }
};

async function agent(prompt, options = {}) {
  const opts = { ...options };
  for (const k of Object.keys(opts)) if (!ALLOWED.has(k)) throw new Error(`unknown agent option ${k}`);
  if (broken("REQ-026")) delete opts.effort;
  if (++state.count > CAPS.agents) throw new CapError(`agent cap ${CAPS.agents} reached`);
  if (request.dryRun) return null;
  if (request.agentLimit != null && state.count > request.agentLimit) { state.dropped++; return null; }
  const label = opts.label || `agent-${state.count}`;
  const phase = opts.phase || state.phase;
  const index = state.index++;
  const key = hash({ prompt, opts });
  const cached = state.replay ? request.journal[index] : null;
  if (cached && cached.key === key && cached.ok) {
    out({ op: "journal", entry: cached });
    out({ op: "progress", event: { kind: "agent", index, label, phase, status: "cached" } });
    return decode(cached.text, opts);
  }
  state.replay = false;
  await acquire();
  try {
    out({ op: "progress", event: { kind: "agent", index, label, phase, status: "running" } });
    let res = opts.resume ? await call("resume", { index, label: opts.resume, prompt })
      : await call("spawn", { index, req: { label, prompt, model: opts.model ?? null, effort: opts.effort ?? null,
        agentType: opts.agentType ?? null, schema: opts.schema ?? null, isolation: opts.isolation ?? null,
        gate: opts.gate ?? null, cwd: null, phase } });
    if (res.ok && opts.gate) {
      const gate = await call("gate", { index, command: opts.gate });
      if (!gate.ok) res = { ok: false, error: gate.output };
    }
    state.spent += res.tokens || 0;
    out({ op: "journal", entry: { index, key, ok: !!res.ok, text: res.text } });
    const status = res.ok ? "done" : res.skipped ? "skipped" : "failed";
    out({ op: "progress", event: { kind: "agent", index, label, phase, status, error: res.error, tokens: res.tokens || 0 } });
    if (!res.ok && broken("REQ-029")) throw new CapError(`agent ${label} failed: ${res.error}`);
    return res.ok ? decode(res.text, opts) : null;
  } finally {
    release();
  }
}

function capped(items, what) {
  if (items.length > CAPS.items && !broken("REQ-020")) throw new CapError(`${what}() takes at most ${CAPS.items} items, got ${items.length}`);
}
const fold = (e) => { if (e instanceof CapError || e instanceof Refused) throw e; return null; };
const parallel = (thunks) => { capped(thunks, "parallel"); return Promise.all(thunks.map((t) => Promise.resolve().then(t).catch(fold))); };
const pipeline = (items, ...stages) => {
  capped(items, "pipeline");
  return Promise.all(items.map(async (item, i) => {
    let value = item;
    try { for (const stage of stages) value = await stage(value, item, i); return value; } catch (e) { return fold(e); }
  }));
};

async function execute(src, args) {
  const { meta, code } = compile(src);
  const total = request.budget ?? null;
  const globals = {
    agent, parallel, pipeline, args, meta,
    phase: (title) => { state.phase = title; out({ op: "progress", event: { kind: "phase", title } }); },
    log: (message) => out({ op: "progress", event: { kind: "log", message: String(message) } }),
    budget: { total, spent: () => state.spent, remaining: () => (total == null ? Infinity : total - state.spent) },
    workflow: async (ref, childArgs) => {
      if (state.nested++ >= CAPS.nested) throw new CapError(`nested workflow cap ${CAPS.nested} reached`);
      const res = await call("load", { ref });
      if (!res.ok) throw new Error(res.message || "workflow not found");
      return execute(res.script, childArgs);
    },
  };
  if (broken("REQ-002")) Object.assign(globals, { process, fetch });
  const context = vm.createContext(globals, { codeGeneration: { strings: broken("REQ-002"), wasm: false } });
  return code.runInContext(context);
}

async function main() {
  let done;
  try {
    const value = await execute(request.script, request.args);
    done = { op: "done", status: "completed", value: value ?? null };
  } catch (e) {
    done = { op: "done", status: e instanceof Refused ? "refused" : "failed", error: String(e && e.message ? e.message : e) };
  }
  process.stdout.write(JSON.stringify({ ...done, agentCount: state.count, dropped: state.dropped }) + "\n",
    () => process.exit(0));
}

readline.createInterface({ input: process.stdin }).on("line", (line) => {
  const msg = JSON.parse(line);
  if (!request) { request = msg; main(); return; }
  const resolve = pending.get(msg.id);
  if (resolve) { pending.delete(msg.id); resolve(msg.result); }
});
