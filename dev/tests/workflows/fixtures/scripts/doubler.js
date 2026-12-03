export const meta = { name: 'doubler', description: 'Doubles a number through one agent' }

const said = await agent(`double ${args.n}`, { label: 'double' })
return { doubled: args.n * 2, said }
