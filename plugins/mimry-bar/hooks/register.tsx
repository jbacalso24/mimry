import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Index, Report, Task } from '../types'

const PANE = 'mimry'
const INDEX_TIMEOUT = 10 * 60 * 1000
// A crashed index run leaves its progress file behind.
const PROGRESS_MAX_AGE = 10 * 1000

const report = atom({ plugin: 'mimry-bar', key: 'report' } as const, null, {
  shape: 'report-1',
})
const work = atom({ plugin: 'mimry-bar', key: 'work' } as const, null)
const isOpen = atom({ plugin: 'mimry-bar', key: 'isOpen' } as const, false)
const isHidden = atom({ plugin: 'mimry-bar', key: 'isHidden' } as const, false)
const page = atom({ plugin: 'mimry-bar', key: 'page' } as const, null)

const count = (n: number, one: string, many = `${one}s`) =>
  `${n.toLocaleString('en-US')} ${n === 1 ? one : many}`

function indexText(index: Index): string {
  if (index.state === 'fresh') return 'index fresh'
  if (index.state === 'stale') return `${count(index.changed, 'file')} changed since the last index`
  if (index.state === 'damaged') return "the index can't be read"
  return index.state === 'not indexed' ? 'not indexed yet' : 'not set up in this folder'
}

const hitText = (task: Task) =>
  `${task.hits} of ${count(task.edited, 'edited file')} in MIMRY's top 5`

// The installed mimry, or the plugin's own version through uvx.
let runner: string[] | null = null

async function refresh($: EngineInterface) {
  const args = ['stats', '--bar', '--session', await $.session.id()]
  const { version } = JSON.parse(
    await $.fs.read(`${$.plugin.root}/.claude-plugin/plugin.json`),
  )
  const runners = runner
    ? [runner]
    : [['mimry'], ['uvx', '--from', `mimry==${version}`, 'mimry']]

  for (const argv of runners) {
    try {
      const ran = await $.process.run([...argv, ...args], { timeoutMs: 60_000 })
      // An older mimry has no --bar and exits with a usage error.
      if (ran.exitCode !== 0) continue
      const next: Report = JSON.parse(ran.stdout)
      runner = argv
      const hidden = (await $.store.get(`hidden:${next.root}`)) === true
      await update($, isHidden, () => hidden)
      await update($, report, () => next)
      return
    } catch {
      // Not installed: try the next one.
    }
  }
}

// Shows how far an index run is while `job` runs.
async function withProgress<T>($: EngineInterface, job: () => Promise<T>): Promise<T> {
  const root = (await read($, report))?.root ?? (await $.session.cwd())
  const file = `${root}/.mimry/progress`
  const timer = $.clock.every(1000, async () => {
    try {
      const { mtimeMs } = await $.fs.stat(file)
      if ((await $.clock.now()) - mtimeMs > PROGRESS_MAX_AGE) return
      const text = (await $.fs.read(file)).replace(/^MIMRY: /, '')
      await update($, work, () => text)
    } catch {
      // No index run right now.
      await update($, work, () => null)
    }
  })
  try {
    return await job()
  } finally {
    timer.cancel()
    await update($, work, () => null)
  }
}

async function run($: EngineInterface, ...commands: string[]) {
  const argv = runner
  if (argv === null || (await read($, work)) !== null) return
  await update($, work, () => 'starting')
  await withProgress($, async () => {
    for (const command of commands) {
      const ran = await $.process.run([...argv, command], { timeoutMs: INDEX_TIMEOUT })
      if (ran.exitCode !== 0) {
        await show($, `mimry ${command} failed`, `${ran.stdout}\n${ran.stderr}`.trim())
        return
      }
    }
  }).catch(error => $.ui.toast(`MIMRY: ${String(error)}`))
  await refresh($)
}

async function show($: EngineInterface, title: string, text: string, isMarkdown = false) {
  await update($, page, () => ({ title, text, isMarkdown }))
  await $.ui.open({ id: PANE, title, focus: true, closeOnEscape: true })
}

async function doctor($: EngineInterface) {
  if (runner === null) return
  const ran = await $.process.run([...runner, 'doctor'], { timeoutMs: 60_000 })
  await show($, 'mimry doctor', `${ran.stdout}\n${ran.stderr}`.trim())
}

async function openContext($: EngineInterface, root: string, context: string) {
  try {
    await show($, 'Context pack', await $.fs.read(`${root}/${context}`), true)
  } catch {
    $.ui.toast('That context pack is gone. The next lookup writes a new one.')
  }
}

async function setHidden($: EngineInterface, hidden: boolean) {
  const root = (await read($, report))?.root
  if (root !== undefined) await $.store.set(`hidden:${root}`, hidden)
  await update($, isHidden, () => hidden)
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({
      name: 'mimry-bar',
      description: 'Show or hide the MIMRY status bar in this repository',
    })
    void refresh($).catch(() => undefined)

    return next(e)
  })

  on('command.run', { command: 'mimry-bar' }, async $ => {
    const hidden = !(await read($, isHidden))
    await setHidden($, hidden)
    if (!hidden) await refresh($)

    return { text: hidden ? 'MIMRY status bar hidden.' : 'MIMRY status bar shown.' }
  })

  on('tool.call', async ($, e, next) => {
    const usesMimry =
      /^mcp__(plugin_mimry_)?mimry__/.test(e.tool) ||
      ((e.tool === 'Bash' || e.tool === 'PowerShell') && /\bmimry\b/.test(String(e.command)))
    if (!usesMimry) return next(e)
    const ran = await withProgress($, () => next(e))
    void refresh($).catch(() => undefined)

    return ran
  })

  on('turn.complete', async ($, e, next) => {
    void refresh($).catch(() => undefined)

    return next(e)
  })

  on('ui.render', { component: 'AbovePrompt' }, async ($, e, next) => {
    const now = await read($, report)
    const busy = await read($, work)
    if (now === null || e.props.hasSurvey || (await read($, isHidden))) return next(e)

    const { Box, Button, Text } = $.ui.resolve(e)
    const { index, task, root } = now
    const state = busy ?? indexText(index)
    const isBroken = busy === null && index.state === 'damaged'
    const canIndex = busy === null && index.state !== 'not set up'
    const setUp = busy === null && index.state === 'not set up' && (
      <Button key="setup" label="Set up" variant="primary" onPress={() => run($, 'init', 'index')} />
    )
    const looked = task !== null && task.mimry + task.grep > 0

    if (!(await read($, isOpen))) {
      const parts = [
        looked && `${count(task.mimry, 'lookup')}, ${count(task.grep, 'grep')}`,
        task !== null && task.edited > 0 && hitText(task),
      ].filter(Boolean)

      return (
        <Box gap={1}>
          <Text bold>MIMRY</Text>
          <Box flexShrink={1}>
            <Text wrap="truncate-end" color={isBroken ? 'error' : undefined} dimColor={!isBroken}>
              {[state, ...parts].join(' | ')}
            </Text>
          </Box>
          {setUp}
          {isBroken && <Button key="doctor" label="Doctor" onPress={() => doctor($)} />}
          <Button key="more" label="More" onPress={() => update($, isOpen, () => true)} />
        </Box>
      )
    }

    const row = (label: string, text: string, color?: string) => (
      <Box gap={1}>
        <Box width={11} flexShrink={0}>
          <Text dimColor>{label}</Text>
        </Box>
        <Box flexShrink={1}>
          <Text wrap="truncate-end" color={color}>
            {text}
          </Text>
        </Box>
      </Box>
    )
    const context = task?.context
    const facts = [
      state,
      index.files > 0 && count(index.files, 'file'),
      index.updated && `updated ${index.updated}`,
    ]
    const greps =
      task !== null && task.answered > 0 ? ` (${task.answered} answered by MIMRY)` : ''

    return (
      <Box flexDirection="column">
        {row('Index', facts.filter(Boolean).join(' | '), isBroken ? 'error' : undefined)}
        {looked &&
          row(
            'Session',
            `${count(task.mimry, 'MIMRY lookup')} | ${count(task.grep, 'grep search', 'grep searches')}${greps}`,
          )}
        {task !== null && task.edited > 0 && row('Hit rate', hitText(task))}
        {task?.query && row('Last query', `"${task.query}" -> ${task.top.join(', ') || 'nothing found'}`)}
        <Box gap={1}>
          {setUp}
          {canIndex && <Button key="index" label="Reindex" onPress={() => run($, 'index')} />}
          <Button key="doctor" label="Doctor" onPress={() => doctor($)} />
          {context && (
            <Button key="context" label="Open context" onPress={() => openContext($, root, context)} />
          )}
          <Button key="less" label="Less" onPress={() => update($, isOpen, () => false)} />
          <Button
            key="hide"
            label="Hide"
            onPress={async () => {
              await setHidden($, true)
              $.ui.toast('MIMRY bar hidden here. /mimry-bar shows it again.')
            }}
          />
        </Box>
      </Box>
    )
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e, next) => {
    const shown = await read($, page)
    if (shown === null) return next(e)
    const { Box, Markdown, Text } = $.ui.resolve(e)

    return shown.isMarkdown ? (
      <Markdown text={shown.text} />
    ) : (
      <Box mono>
        <Text>{shown.text}</Text>
      </Box>
    )
  })
}
