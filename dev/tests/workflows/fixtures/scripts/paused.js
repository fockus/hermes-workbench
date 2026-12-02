export const meta = { name: 'paused', description: 'Two agents around a nested load the host can hold' }

const a = await agent('first', { label: 'a1' })
const c = await workflow('pause', {})
const b = await agent('second', { label: 'b1' })
return { a, b, c }
