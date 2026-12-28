import { expect, mock, test } from 'claude-code/testing'

const BAND = {
  plugin: 'mimry-bar',
  component: 'AbovePrompt',
  props: {
    hasSurvey: false,
    isCollapsed: false,
    isWorking: false,
    maxRows: 12,
    bodyColumns: 100,
    scroll: { offset: 0, bodyRows: 11 },
    view: {},
  },
} as const

const TASK = {
  mimry: 6,
  grep: 1,
  answered: 0,
  edited: 3,
  hits: 2,
  query: 'email validation',
  top: ['src/a.py', 'src/b.py'],
  context: '.mimry/pack.md',
}
const FRESH = { state: 'fresh', changed: 0, files: 4325, updated: '14:32' }

// Stands for the engine and for the mimry command.
async function start($: any, on: any, report: unknown, installed = 'mimry') {
  const ran: string[][] = []
  mock.store(on)
  on('ui.toast', () => ({ value: undefined }))
  on('command.register', () => ({ value: { command: 'mimry-bar' } }))
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  on('session.id', () => ({ value: 's1' }))
  on('fs.read', () => ({ value: '{"version":"1.2.3"}' }))
  on('process.run', (_: unknown, e: { argv: string[] }) => {
    ran.push(e.argv)
    if (e.argv[0] !== installed) throw new Error('not found')
    return { value: { exitCode: 0, stdout: JSON.stringify(report), stderr: '' } }
  })
  await $.session.start({ cwd: '/repo', surface: 'terminal', isInteractive: true })
  return ran
}

for (const surface of ['terminal', 'desktop', 'vscode', 'mobile'] as const) {
  test(`one line, then the details, on ${surface}`, async ($, on) => {
    await start($, on, { root: '/repo', index: FRESH, task: TASK })
    const ui = await $.ui.mount({ ...BAND, surface })
    const line = await ui.find({ type: 'Text', text: /index fresh/ })
    expect(line?.text).toBe(
      "index fresh | 6 lookups, 1 grep | 2 of 3 edited files in MIMRY's top 5",
    )
    await ui.press({ key: 'more' })
    const files = await ui.find({ type: 'Text', text: /4,325 files/ })
    expect(files?.text).toBe('index fresh | 4,325 files | updated 14:32')
    expect((await ui.find({ type: 'Text', text: /email/ }))?.text).toBe(
      '"email validation" -> src/a.py, src/b.py',
    )
    await ui.unmount()
  })
}

test('falls back to uvx at the plugin version', async ($, on) => {
  const ran = await start($, on, { root: '/repo', index: FRESH, task: null }, 'uvx')
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  expect((await ui.find({ type: 'Text', text: /index/ }))?.text).toBe('index fresh')
  expect(ran.at(-1)?.slice(0, 4)).toEqual(['uvx', '--from', 'mimry==1.2.3', 'mimry'])
  await ui.unmount()
})

test('a folder MIMRY does not know offers to set it up', async ($, on) => {
  const index = { state: 'not set up', changed: 0, files: 0, updated: null }
  const ran = await start($, on, { root: '/repo', index, task: null })
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  await ui.press({ key: 'setup' })
  expect(ran.map(argv => argv.slice(1).join(' '))).toContain('init')
  expect(ran.map(argv => argv.slice(1).join(' '))).toContain('index')
  await ui.unmount()
})

test('Hide takes the bar away here, the command brings it back', async ($, on) => {
  await start($, on, { root: '/repo', index: FRESH, task: TASK })
  const ui = await $.ui.mount({ ...BAND, surface: 'terminal' })
  await ui.press({ key: 'more' })
  await ui.press({ key: 'hide' })
  expect(await ui.find({ type: 'Text', text: /index/ })).toBe(undefined)
  await $.command.run({ command: 'mimry-bar', args: '' } as any)
  expect((await ui.find({ type: 'Text', text: /4,325/ })) !== undefined).toBe(true)
  await ui.unmount()
})
