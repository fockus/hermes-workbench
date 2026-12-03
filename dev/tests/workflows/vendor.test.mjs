// Vendored pi-subagents core (workflow-engine Task 2): imports, hashes, audit and the replacement validator.
import { test } from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { existsSync, readFileSync, readdirSync, statSync } from "node:fs";
import { homedir } from "node:os";
import { dirname, join, relative } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const REPO = join(dirname(fileURLToPath(import.meta.url)), "..", "..");
const PLUGIN = join(REPO, "workflows");
const VENDOR = join(PLUGIN, "vendor", "pi-subagents");
const UPSTREAM = join(homedir(), ".pi/agent/npm/node_modules/@tintinweb/pi-subagents/dist/workflow");
const COPIED = ["runtime.js", "worker-source.js", "journal.js", "meta.js", "progress.js"];
const IMPORT_RE = /(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)['"]([^'"]+)['"]/g;
const NETWORK_RE = /\bfetch\s*\(|node:(?:http|https|http2|net|tls|dgram|dns)\b|\bXMLHttpRequest\b|\bWebSocket\b/;

const read = (path) => readFileSync(path, "utf-8");
const sha256 = (path) => createHash("sha256").update(readFileSync(path)).digest("hex");
const files = (dir, pred) => readdirSync(dir).flatMap((name) => {
  const path = join(dir, name);
  return statSync(path).isDirectory() ? files(path, pred) : pred(name) ? [path] : [];
});

/** SOURCE.md rows `| file | sha256 | origin |`. */
function sourceRows() {
  const rows = new Map();
  for (const line of read(join(VENDOR, "SOURCE.md")).split("\n")) {
    const m = /^\|\s*`?([\w.-]+)`?\s*\|\s*([0-9a-f]{64})\s*\|\s*(.+?)\s*\|\s*$/.exec(line);
    if (m) rows.set(m[1], { hash: m[2], origin: m[3] });
  }
  return rows;
}

test("every vendored module imports only node: modules or siblings", () => {
  const modules = files(VENDOR, (n) => n.endsWith(".js"));
  assert.ok(modules.length >= COPIED.length + 1, `vendored modules: ${modules.map((p) => relative(VENDOR, p))}`);
  for (const path of modules) {
    const bad = [...read(path).matchAll(IMPORT_RE)].map((m) => m[1])
      .filter((spec) => !spec.startsWith("node:") && !spec.startsWith("./") && !spec.startsWith("../"));
    assert.deepEqual(bad, [], `${relative(VENDOR, path)} imports ${bad}`);
  }
  for (const banned of ["host.js", "saved.js", "entry.js", "task.js", "collisions.js", "tool-description.js"]) {
    assert.ok(!existsSync(join(VENDOR, banned)), `${banned} must not be vendored`);
  }
});

test("SOURCE.md pins 0.23.0 and the hash of every file", () => {
  const text = read(join(VENDOR, "SOURCE.md"));
  assert.match(text, /0\.23\.0/);
  const rows = sourceRows();
  for (const name of [...COPIED, "json-schema.js", "LICENSE"]) {
    const row = rows.get(name);
    assert.ok(row, `SOURCE.md has no row for ${name}`);
    assert.equal(sha256(join(VENDOR, name)), row.hash, `${name} differs from its SOURCE.md hash`);
  }
  assert.match(rows.get("json-schema.js").origin, /replaced/i);
  for (const name of COPIED) assert.match(rows.get(name).origin, /copied/i);
  if (existsSync(UPSTREAM)) {
    for (const name of COPIED) assert.equal(sha256(join(UPSTREAM, name)), rows.get(name).hash, `${name} is not upstream`);
  }
});

test("AUDIT.md records a verdict per audited source file", () => {
  const audit = read(join(PLUGIN, "vendor", "AUDIT.md"));
  for (const src of ["runtime.ts", "worker-source.ts", "journal.ts", "meta.ts", "progress.ts", "json-schema.ts"]) {
    assert.match(audit, new RegExp(`\\|\\s*\`?${src.replace(".", "\\.")}\`?\\s*\\|[^\\n]*\\b(accepted|replaced)\\b`, "i"),
      `AUDIT.md has no verdict for ${src}`);
  }
});

test("the plugin tree has no Python file and no network use", () => {
  // vendor/ and runner/ only: the Python plugin package (WE-CORE) lives beside them in workflows/.
  assert.deepEqual([join(PLUGIN, "vendor"), join(PLUGIN, "runner")].flatMap((d) => files(d, (n) => n.endsWith(".py"))), []);
  for (const path of files(PLUGIN, (n) => /\.(m?js)$/.test(n))) {
    assert.doesNotMatch(read(path), NETWORK_RE, `${relative(PLUGIN, path)} reaches the network`);
  }
});

const STR = { type: "string" };
const FIXTURES = [
  // [case, schema, value, valid]
  ["object ok", { type: "object", properties: { a: STR, n: { type: "number" } } }, { a: "x", n: 1 }, true],
  ["object wrong field type", { type: "object", properties: { a: STR } }, { a: 1 }, false],
  ["object not an object", { type: "object" }, [1], false],
  ["object null", { type: "object" }, null, false],
  ["object extra allowed", { type: "object", properties: { a: STR } }, { a: "x", b: 2 }, true],
  ["object extra refused", { type: "object", properties: { a: STR }, additionalProperties: false }, { a: "x", b: 2 }, false],
  ["object extra by schema", { type: "object", additionalProperties: { type: "integer" } }, { b: 2 }, true],
  ["object extra by schema bad", { type: "object", additionalProperties: { type: "integer" } }, { b: 2.5 }, false],
  ["array ok", { type: "object", properties: { l: { type: "array", items: STR } } }, { l: ["a", "b"] }, true],
  ["array bad item", { type: "object", properties: { l: { type: "array", items: STR } } }, { l: ["a", 2] }, false],
  ["array not array", { type: "object", properties: { l: { type: "array" } } }, { l: "a" }, false],
  ["array of objects", { type: "object", properties: { l: { type: "array", items: { type: "object", required: ["t"] } } } },
    { l: [{ t: 1 }, {}] }, false],
  ["enum ok", { type: "object", properties: { s: { enum: ["low", "high"] } } }, { s: "low" }, true],
  ["enum bad", { type: "object", properties: { s: { type: "string", enum: ["low", "high"] } } }, { s: "mid" }, false],
  ["enum number", { type: "object", properties: { s: { enum: [1, 2] } } }, { s: 2 }, true],
  ["required ok", { type: "object", required: ["a"], properties: { a: STR } }, { a: "" }, true],
  ["required missing", { type: "object", required: ["a", "b"] }, { a: 1 }, false],
  ["nested required", { type: "object", properties: { o: { type: "object", required: ["x"] } } }, { o: {} }, false],
  ["boolean and integer", { type: "object", properties: { b: { type: "boolean" }, i: { type: "integer" } } },
    { b: false, i: 3 }, true],
  ["integer fraction", { type: "object", properties: { i: { type: "integer" } } }, { i: 1.5 }, false],
  ["enum object in another key order", { type: "object", enum: [{ kind: "review", ok: true }] },
    { ok: true, kind: "review" }, true],
  ["type list", { type: "object", properties: { v: { type: ["string", "null"] } } }, { v: null }, true],
];
const BAD_SCHEMAS = [["not an object", "x"], ["array root", []], ["non-object root", { type: "array" }], ["null", null]];

async function upstream() {
  try {
    return await import(pathToFileURL(join(UPSTREAM, "json-schema.js")).href);
  } catch {
    return null;
  }
}

test("the replacement validator accepts and rejects the same fixtures as upstream", async (t) => {
  const ours = await import(pathToFileURL(join(VENDOR, "json-schema.js")).href);
  const theirs = await upstream();
  if (!theirs) t.diagnostic("upstream json-schema.js not importable; checked against recorded verdicts only");
  for (const [name, schema, value, valid] of FIXTURES) {
    for (const [who, mod] of [["ours", ours], ["upstream", theirs]]) {
      if (!mod) continue;
      const compiled = mod.compileJsonSchema(schema);
      assert.ok(compiled.ok, `${who} did not compile ${name}`);
      const verdict = compiled.compiled.check(value);
      assert.equal(verdict === true, valid, `${who}: ${name} gave ${verdict}`);
      if (!valid) assert.equal(typeof verdict, "string");
    }
  }
  for (const [name, schema] of BAD_SCHEMAS) {
    for (const mod of [ours, theirs].filter(Boolean)) assert.equal(mod.compileJsonSchema(schema).ok, false, name);
  }
  const big = { type: "object", description: "x".repeat(70 * 1024) };
  assert.equal(ours.compileJsonSchema(big).ok, false, "a schema over 64 KiB compiled");
  const kept = ours.compileJsonSchema(FIXTURES[0][1]);
  assert.equal(kept.compiled.schema, FIXTURES[0][1], "compiled.schema is not the schema as given");
});

test("the replacement validator names the failing path", async () => {
  const ours = await import(pathToFileURL(join(VENDOR, "json-schema.js")).href);
  const { compiled } = ours.compileJsonSchema({ type: "object", properties: { o: { type: "object", required: ["x"] } } });
  assert.match(compiled.check({ o: {} }), /\$\.o/);
});
