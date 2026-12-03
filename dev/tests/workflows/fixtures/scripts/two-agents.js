export const meta = { name: 'two-agents', description: 'Two agents in sequence' }

const a = await agent('first', { label: 'a1' })
const b = await agent('second', { label: 'b1' })
return { a, b }
