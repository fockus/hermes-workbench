export const meta = { name: 'all-options', description: 'Every agent option', phases: [{ title: 'P' }] }

const OK = { type: 'object', properties: { ok: { type: 'boolean' } }, required: ['ok'] }
const first = await agent('all options', {
  label: 'L1', phase: 'P', schema: OK, model: 'codex:gpt-5.6-sol', effort: 'high',
  isolation: 'worktree', agentType: 'mb-reviewer', gate: 'true',
})
const again = await agent('continue please', { resume: 'L1' })
return { first, again, total: budget.total, spent: budget.spent(), left: budget.total ? budget.remaining() : null }
