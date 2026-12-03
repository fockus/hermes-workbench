// The pattern templates (workflow-engine Task 9) run on workflows/runner/main.mjs against a scripted
// fake host (fixtures/templates/host.mjs).
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { prescan } from "../../workflows/runner/prescan.mjs";
import { extractMeta } from "../../workflows/vendor/pi-subagents/meta.js";
import { NAMES, ok, runTemplate, template } from "./fixtures/templates/host.mjs";

const SKILL = join(dirname(fileURLToPath(import.meta.url)), "..", "..", "workflows", "skills",
  "workflow-patterns", "SKILL.md");
const hasNumeric = (s) => !!s && typeof s === "object" && (["number", "integer"].includes(s.type)
  || Object.values(s.properties ?? {}).some(hasNumeric) || hasNumeric(s.items));
const enums = (s) => (!s || typeof s !== "object" ? []
  : [...(s.enum ?? []), ...Object.values(s.properties ?? {}).flatMap(enums), ...enums(s.items)]);
const completed = (seen) => assert.deepEqual([seen.done?.status, seen.code], ["completed", 0],
  seen.done?.error ?? seen.stderr);

test("every template has meta.name, meta.whenToUse and passes the runner's pre-scan", () => {
  for (const name of NAMES) {
    const source = template(name);
    assert.ok(source.startsWith("export const meta"), `${name} does not start with its meta block`);
    assert.doesNotThrow(() => prescan(source), `${name} fails the pre-scan`);
    const { meta } = extractMeta(source);
    assert.equal(meta.name, name);
    assert.ok(meta.whenToUse?.trim(), `${name} has no whenToUse`);
  }
});

test("the workflow-patterns skill starts from a single agent and names every base pattern", () => {
  const body = readFileSync(SKILL, "utf-8").toLowerCase();
  assert.ok(body.startsWith("---\nname: workflow-patterns\n"));
  assert.ok(body.indexOf("single agent") >= 0 && body.indexOf("single agent") < body.indexOf("chain"));
  for (const name of NAMES.slice(0, 5)) assert.ok(body.includes(name), `the skill does not name ${name}`);
  assert.match(body, /no pattern[^\n]*route/);
  assert.match(body, /when not to use/);
});

test("route offers a single-agent route and runs one agent when the classifier picks it", async () => {
  const seen = await runTemplate("route", { task: "translate this" },
    { answer: (req) => (req.label === "route" ? ok({ route: "single-agent" }) : ok("translated")) });
  completed(seen);
  assert.ok(enums(seen.spawns[0].schema).some((e) => /single/.test(e)));
  assert.deepEqual(seen.labels, ["route", "single-agent"]);
  assert.deepEqual(seen.loads, []);
  assert.equal(seen.done.value.output, "translated");
});

test("route runs the chosen pattern as a nested workflow, and offers evaluate only with its guardrails", async () => {
  const seen = await runTemplate("route", { task: "a then b" }, {
    answer: (req) => (req.label === "route" ? ok({ route: "chain", steps: ["do a", "do b"] }) : ok(`did ${req.label}`)),
  });
  completed(seen);
  assert.deepEqual(seen.loads, [{ name: "chain" }]);
  assert.deepEqual(seen.labels, ["route", "step-1", "step-2"]);
  assert.ok(!enums(seen.spawns[0].schema).includes("evaluate"));
  const guarded = await runTemplate("route", { task: "t", max_iterations: 2, threshold: 0.5 },
    { answer: () => ok({ route: "single-agent" }) });
  assert.ok(enums(guarded.spawns[0].schema).includes("evaluate"));
});

for (const args of [{ task: "t" }, { task: "t", max_iterations: 3 }, { task: "t", threshold: 0.9 }]) {
  test(`evaluate refuses before any spawn with args ${JSON.stringify(args)}`, async () => {
    const seen = await runTemplate("evaluate", args);
    assert.equal(seen.done?.status, "failed");
    assert.match(seen.done.error, /max_iterations|threshold/);
    assert.deepEqual(seen.spawns, []);
  });
}

/** Evaluate with a scorer that answers `scores` in order; drafts are named after their round. */
function scored(scores) {
  let k = 0;
  return (req) => (hasNumeric(req.schema)
    ? ok({ score: scores[Math.min(k++, scores.length - 1)], feedback: "more" })
    : ok(`DRAFT-${req.label}`));
}

test("evaluate stops after two rounds without improvement and returns the best", async () => {
  const seen = await runTemplate("evaluate", { task: "haiku", max_iterations: 8, threshold: 0.9 },
    { answer: scored([0.5, 0.7, 0.6, 0.6, 0.6]) });
  completed(seen);
  assert.equal(seen.spawns.filter((r) => hasNumeric(r.schema)).length, 4);
  assert.ok(!hasNumeric(seen.spawns[0].schema));
  assert.deepEqual([seen.done.value.best.draft, seen.done.value.best.score], ["DRAFT-generate:2", 0.7]);
  assert.equal(seen.done.value.stopped, "plateau");
});

test("evaluate stops at the threshold and at max_iterations", async () => {
  const high = await runTemplate("evaluate", { task: "t", max_iterations: 8, threshold: 0.9 },
    { answer: scored([0.5, 0.95]) });
  assert.deepEqual([high.spawns.filter((r) => hasNumeric(r.schema)).length, high.done.value.stopped], [2, "threshold"]);
  assert.equal(high.done.value.best.score, 0.95);
  const capped = await runTemplate("evaluate", { task: "t", max_iterations: 3, threshold: 0.99 },
    { answer: scored([0.1, 0.2, 0.3, 0.4]) });
  assert.deepEqual([capped.spawns.filter((r) => hasNumeric(r.schema)).length, capped.done.value.stopped],
    [3, "max_iterations"]);
  assert.equal(capped.done.value.best.draft, "DRAFT-generate:3");
});

test("parallel voting returns the majority answer", async () => {
  const votes = { "vote:1": "B", "vote:2": "A ", "vote:3": "B", "vote:4": "C", "vote:5": "B", "vote:6": "B" };
  const seen = await runTemplate("parallel", { mode: "voting", task: "pick", n: 6 },
    { answer: (req) => ok({ answer: votes[req.label] }) });
  completed(seen);
  assert.equal(seen.spawns.length, 6);
  assert.deepEqual([seen.done.value.answer, seen.done.value.counts], ["B", { B: 4, A: 1, C: 1 }]);
});

test("parallel sectioning runs every part, then merges them", async () => {
  const seen = await runTemplate("parallel", { mode: "sectioning", task: "audit", parts: ["api", "db"] },
    { answer: (req) => ok(req.label === "merge" ? "merged" : `notes on ${req.label}`) });
  completed(seen);
  assert.deepEqual(seen.labels.slice(0, 2).sort(), ["section:1", "section:2"]);
  assert.equal(seen.labels[2], "merge");
  assert.match(seen.spawns[2].prompt, /notes on section:1[\s\S]*notes on section:2/);
  assert.equal(seen.done.value.merged, "merged");
});

test("chain gates every step and stops at the first failing gate", async () => {
  const steps = [{ prompt: "one", gate: "test 1" }, { prompt: "two", gate: "test 2" }, { prompt: "three" }];
  const seen = await runTemplate("chain", { steps },
    { gate: (msg) => ({ ok: msg.command !== "test 2", output: "boom" }) });
  completed(seen);
  assert.deepEqual(seen.labels, ["step-1", "step-2"]);
  assert.deepEqual(seen.gates.map((g) => g.command), ["test 1", "test 2"]);
  assert.deepEqual([seen.done.value.completed, seen.done.value.stoppedAt], [false, 2]);
  const empty = await runTemplate("chain", { steps: ["a", "b"] }, { answer: () => ok("  ") });
  assert.deepEqual([empty.labels, empty.done.value.stoppedAt], [["step-1"], 1]);
  const full = await runTemplate("chain", { steps: ["a", "b"] }, { answer: (req) => ok(`out ${req.label}`) });
  assert.match(full.spawns[1].prompt, /out step-1/);
  assert.deepEqual([full.done.value.completed, full.done.value.output], [true, "out step-2"]);
});

test("orchestrate plans with a schema, runs the planned steps, then the synthesis", async () => {
  const plan = { steps: [{ title: "x", prompt: "do x" }, { title: "y", prompt: "do y" }] };
  const seen = await runTemplate("orchestrate", { task: "big job" }, {
    answer: (req) => (req.label === "plan" ? ok(plan) : ok(req.label === "synthesis" ? "all done" : `res ${req.label}`)),
  });
  completed(seen);
  assert.equal(seen.spawns[0].schema.properties.steps.type, "array");
  assert.deepEqual(seen.labels.slice(1, 3).sort(), ["step:x", "step:y"]);
  assert.equal(seen.labels[3], "synthesis");
  assert.match(seen.spawns[3].prompt, /res step:x[\s\S]*res step:y/);
  assert.equal(seen.done.value.synthesis, "all done");
});

test("adversarial-verify drafts through chain and attacks through parallel voting", async () => {
  const seen = await runTemplate("adversarial-verify", { task: "prove it", n: 3 }, {
    answer: (req) => (req.label.startsWith("vote:")
      ? ok({ answer: req.label === "vote:2" ? "holds" : "refuted" }) : ok("the draft")),
  });
  completed(seen);
  assert.deepEqual(seen.loads, [{ name: "chain" }, { name: "parallel" }]);
  assert.match(seen.spawns[1].prompt, /the draft/);
  assert.deepEqual([seen.done.value.verdict, seen.done.value.draft], ["refuted", "the draft"]);
});

test("judge-panel makes candidates through parallel sectioning and picks one by judge vote", async () => {
  const seen = await runTemplate("judge-panel", { task: "name it", candidates: 2, judges: 3 }, {
    answer: (req) => (req.label.startsWith("vote:") ? ok({ answer: req.label === "vote:1" ? "1" : "2" })
      : ok(`idea ${req.label}`)),
  });
  completed(seen);
  assert.deepEqual(seen.loads, [{ name: "parallel" }, { name: "parallel" }]);
  assert.ok(!seen.labels.includes("merge"));
  assert.deepEqual(enums(seen.spawns.find((r) => r.label === "vote:1").schema), ["1", "2"]);
  assert.deepEqual([seen.done.value.winner, seen.done.value.output], [2, "idea section:2"]);
});

test("loop-until-dry repeats parallel sweeps until a round finds nothing new", async () => {
  const rounds = [["a", "b"], ["b", "c"], ["a", "c", "none"]];
  let call = 0;
  const seen = await runTemplate("loop-until-dry", { task: "find bugs", max_rounds: 6 },
    { answer: () => ok(rounds[Math.min(call++, rounds.length - 1)].join("\n")) });
  completed(seen);
  assert.deepEqual(seen.loads, [{ name: "parallel" }, { name: "parallel" }, { name: "parallel" }]);
  assert.deepEqual([seen.done.value.findings, seen.done.value.rounds, seen.done.value.dry], [["a", "b", "c"], 3, true]);
  const capped = await runTemplate("loop-until-dry", { task: "t", max_rounds: 2 },
    { answer: () => ok(`f${call++}`) });
  assert.deepEqual([capped.loads.length, capped.done.value.dry], [2, false]);
});


// Fix round 1 (Astra review): a failed agent is the host answering ok false (a timeout).
const fail = { ok: false, error: "timed out" };
const tieVotes = (req) => (req.label === "vote:1" ? ok({ answer: "holds" })
  : req.label === "vote:2" ? ok({ answer: "refuted" }) : req.label.startsWith("vote:") ? fail : ok("the draft"));

test("parallel voting has no answer without a strict majority of the requested voters", async () => {
  const seen = await runTemplate("parallel", { mode: "voting", task: "pick", n: 3 }, { answer: tieVotes });
  completed(seen);
  assert.deepEqual([seen.done.value.answer, seen.done.value.votes], [null, ["holds", "refuted", null]]);
  const verify = await runTemplate("adversarial-verify", { task: "prove it", n: 3 }, { answer: tieVotes });
  assert.equal(verify.done?.status, "failed");
  assert.match(verify.done.error, /no majority/);
});

test("parallel voting counts an answer named like an Object.prototype key", async () => {
  const seen = await runTemplate("parallel", { mode: "voting", task: "pick", n: 3 },
    { answer: (req) => ok({ answer: req.label === "vote:1" ? "constructor" : "x" }) });
  completed(seen);
  assert.deepEqual([seen.done.value.answer, seen.done.value.counts], ["x", { constructor: 1, x: 2 }]);
});

test("judge-panel fails when the judges reach no majority", async () => {
  const seen = await runTemplate("judge-panel", { task: "name it", candidates: 2, judges: 3 },
    { answer: (req) => (req.label.startsWith("vote:") ? fail : ok(`idea ${req.label}`)) });
  assert.equal(seen.done?.status, "failed");
  assert.match(seen.done.error, /no majority/);
});

test("evaluate treats a score outside 0..1 as missing", async () => {
  const seen = await runTemplate("evaluate", { task: "t", max_iterations: 5, threshold: 0.9 },
    { answer: scored([4]) });
  completed(seen);
  assert.deepEqual([seen.done.value.best, seen.done.value.history, seen.done.value.stopped],
    [null, [null, null], "plateau"]);
});

test("evaluate pairs the best draft with the feedback on that draft", async () => {
  const scores = [0.5, 0.3, 0.3];
  let k = 0;
  const seen = await runTemplate("evaluate", { task: "t", max_iterations: 5, threshold: 0.9 }, {
    answer: (req) => (hasNumeric(req.schema)
      ? ok({ score: scores[k++], feedback: `fb on ${req.prompt.match(/DRAFT-generate:\d+/)[0]}` })
      : ok(`DRAFT-${req.label}`)),
  });
  completed(seen);
  const third = seen.spawns.find((r) => r.label === "generate:3").prompt;
  assert.match(third, /DRAFT-generate:1[\s\S]*fb on DRAFT-generate:1/);
  assert.doesNotMatch(third, /fb on DRAFT-generate:2/);
});

test("loop-until-dry is not dry when an area failed, and names it", async () => {
  const seen = await runTemplate("loop-until-dry", { task: "t", areas: ["api", "db"] },
    { answer: (req) => (req.label === "section:2" ? fail : ok("none")) });
  completed(seen);
  assert.deepEqual([seen.done.value.dry, seen.done.value.missed, seen.done.value.rounds], [false, ["db"], 1]);
});

test("parallel sectioning refuses to merge when a part failed", async () => {
  const seen = await runTemplate("parallel", { mode: "sectioning", task: "audit", parts: ["api", "db"] },
    { answer: (req) => (req.label === "section:2" ? fail : ok("notes")) });
  assert.equal(seen.done?.status, "failed");
  assert.match(seen.done.error, /db/);
  assert.ok(!seen.labels.includes("merge"));
});

// Fix round 2: an empty or whitespace-only reply is a failed part, not an output.
test("loop-until-dry is not dry when an area answered blank, and names it", async () => {
  const seen = await runTemplate("loop-until-dry", { task: "t", areas: ["api", "db"] },
    { answer: (req) => (req.label === "section:2" ? ok("   ") : ok("none")) });
  completed(seen);
  assert.deepEqual([seen.done.value.dry, seen.done.value.missed], [false, ["db"]]);
});

test("parallel sectioning refuses to merge when a part answered empty", async () => {
  const seen = await runTemplate("parallel", { mode: "sectioning", task: "audit", parts: ["api", "db"] },
    { answer: (req) => (req.label === "section:2" ? ok("") : ok("notes")) });
  assert.equal(seen.done?.status, "failed");
  assert.match(seen.done.error, /not merged: db/);
  assert.ok(!seen.labels.includes("merge"));
});

test("chain keeps the run-wide gate when a step gate is empty, and gives every step the task", async () => {
  const seen = await runTemplate("chain", { task: "SOURCE-TEXT", gate: "make test",
    steps: [{ prompt: "translate the source", gate: "" }, "polish it"] }, { answer: (req) => ok(`out ${req.label}`) });
  completed(seen);
  assert.deepEqual(seen.gates.map((g) => g.command), ["make test", "make test"]);
  assert.ok(seen.spawns.every((r) => r.prompt.includes("SOURCE-TEXT")));
});

test("orchestrate fails before any worker when the plan is over max_steps", async () => {
  const plan = { steps: [{ title: "x", prompt: "do x" }, { title: "y", prompt: "do y" }] };
  const seen = await runTemplate("orchestrate", { task: "job", max_steps: 1 },
    { answer: (req) => (req.label === "plan" ? ok(plan) : ok("res")) });
  assert.equal(seen.done?.status, "failed");
  assert.match(seen.done.error, /max_steps 1/);
  assert.deepEqual(seen.labels, ["plan"]);
});
