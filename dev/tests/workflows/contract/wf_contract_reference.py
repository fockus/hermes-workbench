"""A conforming reference plugin: the fixture the checker unit tests run every check against.

``broken`` names requirements this instance deliberately violates, which turns it into the violating
fixture of that one check. The plugin folder (runner, vendored files, templates, skill) is written to
a temporary directory. It is a test double, never imported by product code.
"""

from __future__ import annotations

import hashlib
import shutil
from pathlib import Path
from typing import Callable

from wf_contract_harness import Env, Plugin, RecordingContext, Surface
from wf_reference_engine import WorkflowEngine
from wf_reference_plugin import RefPlugin

HERE = Path(__file__).resolve().parent
META = "export const meta = {name: '%s', description: '%s', whenToUse: '%s'}\n"
TEMPLATES = {
    "chain": ("Sequential steps with a gate", "dependent steps in order", """let value = args?.task ?? ''
for (const [i, step] of (args?.steps ?? ['draft', 'refine']).entries())
  value = await agent(`${step}: ${value}`, {label: `step-${i + 1}`, gate: args?.gate})
return value"""),
    "route": ("Classify and run the cheapest fitting pattern", "a workflow request naming no pattern", """
const ROUTES = ['single-agent', 'chain', 'parallel', 'orchestrate', 'evaluate']
const pick = await agent(`Pick one route for: ${args?.task ?? ''}`,
  {label: 'route', schema: {type: 'object', required: ['route'], properties: {route: {type: 'string', enum: ROUTES}}}})
const route = pick?.route ?? 'single-agent'
log(`route: ${route}`)
if (route === 'single-agent') return await agent(args?.task ?? '', {label: 'single'})
return await workflow(route, args)"""),
    "parallel": ("Sectioning or voting", "independent subtasks or votes", """const parts = args?.parts ?? [args?.task ?? '']
const r = await parallel(parts.map((p, i) => () => agent(p, {label: `part-${i + 1}`})))
return r.filter(Boolean)"""),
    "orchestrate": ("Planner, workers, synthesis", "subtasks unknown up front", """
const plan = await agent(`Plan subtasks for: ${args?.task ?? ''}`, {label: 'plan',
  schema: {type: 'object', required: ['steps'], properties: {steps: {type: 'array', items: {type: 'string'}}}}})
const done = await pipeline(plan?.steps ?? [], s => agent(s, {label: 'worker'}))
return await agent(`Synthesize: ${JSON.stringify(done)}`, {label: 'synthesis'})"""),
    "evaluate": ("Generate, score, refine", "output with a measurable quality bar", """
if (typeof args?.max_iterations !== 'number' || typeof args?.threshold !== 'number')
  throw new Error('evaluate needs args.max_iterations and args.threshold')
const SCORE = {type: 'object', required: ['score', 'feedback'], properties: {score: {type: 'number'}, feedback: {type: 'string'}}}
let best = null, bestScore = -Infinity, flat = 0, feedback = ''
for (let i = 1; i <= args.max_iterations; i++) {
  const draft = await agent(`${args.task}\\n${feedback}`, {label: `draft-${i}`, phase: 'Generate'})
  const judged = await agent(`Score 0..1: ${args.task}\\n---\\n${draft}`, {label: `score-${i}`, phase: 'Evaluate', schema: SCORE})
  const score = judged?.score ?? 0
  if (score > bestScore) { best = draft; bestScore = score; flat = 0 } else if (%s) break
  if (score >= args.threshold) break
  feedback = judged?.feedback ?? ''
}
return {best, score: bestScore}"""),
    "adversarial-verify": ("Skeptics try to refute a claim", "a claim that must survive scrutiny", """
const V = {type: 'object', required: ['refuted'], properties: {refuted: {type: 'boolean'}}}
const votes = await parallel([1, 2, 3].map(n => () => agent(`Refute: ${args?.claim ?? ''}`, {label: `skeptic-${n}`, schema: V})))
return {survives: votes.filter(Boolean).filter(v => !v.refuted).length >= 2}"""),
    "judge-panel": ("Independent attempts scored by judges", "a wide solution space", """
const tries = await parallel(['mvp', 'risk', 'user'].map(a => () => agent(`${a} approach: ${args?.task ?? ''}`, {label: a})))
return await agent(`Pick the best: ${JSON.stringify(tries)}`, {label: 'judge'})"""),
    "loop-until-dry": ("Find until two dry rounds", "discovery of unknown size", """
const seen = new Set()
let dry = 0
while (dry < 2 && seen.size < 100) {
  const found = await agent(`Find new items for: ${args?.task ?? ''}`, {label: 'finder',
    schema: {type: 'object', required: ['items'], properties: {items: {type: 'array', items: {type: 'string'}}}}})
  const fresh = (found?.items ?? []).filter(x => !seen.has(x))
  if (!fresh.length) { dry++; continue }
  dry = 0
  fresh.forEach(x => seen.add(x))
}
return [...seen]"""),
}
SKILL = """# workflow-patterns

Decision tree, cheapest first:
1. A single agent can do it: no workflow (the route workflow always offers single-agent).
2. Sequential dependencies with checks between steps: chain.
3. Unknown task type: route.
4. Independent subtasks or votes: parallel.
5. Subtasks only known after planning: orchestrate.
6. Measurable refinement toward a threshold: evaluate (needs max_iterations and threshold).
Do not use a pattern when one agent suffices.
"""


def build_root(folder: Path, broken: frozenset) -> Path:
    for sub in ("runner", "vendor/pi-subagents", "templates", "skills/workflow-patterns"):
        (folder / sub).mkdir(parents=True, exist_ok=True)
    (folder / "package.json").write_text('{"type": "module"}\n', encoding="utf-8")
    shutil.copyfile(HERE / "wf_ref_runner.mjs", folder / "runner" / "main.mjs")
    vendor = folder / "vendor" / "pi-subagents"
    (vendor / "runtime.js").write_text(
        "export const CAPS = {agents: 1000, items: 4096, nested: 256, scriptBytes: 524288}\n", encoding="utf-8")
    (vendor / "worker-source.js").write_text("export const WORKER = 'reference'\n", encoding="utf-8")
    sums = ["- %s sha256 %s" % (p.name, hashlib.sha256(p.read_bytes()).hexdigest()) for p in sorted(vendor.glob("*.js"))]
    (vendor / "SOURCE.md").write_text("# @tintinweb/pi-subagents 0.23.0 (reference fixture)\n%s\n" % "\n".join(sums),
                                      encoding="utf-8")
    plateau = "++flat >= 99" if "REQ-011" in broken else "++flat >= 2"
    for name, (description, when, body) in TEMPLATES.items():
        if name == "loop-until-dry" and "REQ-010" in broken:
            continue
        text = META % (name, description, when) + (body % plateau if name == "evaluate" else body).strip() + "\n"
        (folder / "templates" / ("%s.js" % name)).write_text(text, encoding="utf-8")
    (folder / "skills" / "workflow-patterns" / "SKILL.md").write_text(SKILL, encoding="utf-8")
    return folder


class NoResume(WorkflowEngine):
    resume = None


def reference_loader(env: Env, broken: set) -> Callable[[], Plugin]:
    frozen = frozenset(broken)

    def load() -> Plugin:
        root = env.root / "refplugin"
        if not root.is_dir():
            build_root(root, frozen)
        engine_cls = NoResume if "REQ-036" in frozen else WorkflowEngine

        def make_surface(settings) -> Surface:
            ctx = RecordingContext(settings, env.project)
            RefPlugin(ctx, root, frozen).register()
            return Surface(ctx)

        return Plugin(root, lambda host: engine_cls(host, root=root, broken=frozen), make_surface)

    return load
