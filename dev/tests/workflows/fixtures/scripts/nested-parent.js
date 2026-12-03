export const meta = { name: 'nested-parent', description: 'Calls a saved child workflow' }

const child = await workflow('doubler', { n: args.n })
return { child }
