export const meta = { name: 'date-after-agent', description: 'Reads the clock after its first agent' }

const first = await agent('first', { label: 'first' })
const stamp = Date.now()
return { first, stamp }
