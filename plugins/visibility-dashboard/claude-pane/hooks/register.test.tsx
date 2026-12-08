import type { On } from 'claude-code'
import { expect, mock, test } from 'claude-code/testing'
import type { Section } from '../types'

const PANE = {
  plugin: 'queuekeeper', component: 'Pane', requestId: 'queuekeeper',
  props: { title: 'Queuekeeper', isFocused: false, bodyColumns: 60, placement: 'dock',
    scroll: { offset: 0, bodyRows: 40 }, view: {} },
} as const
const AT = 1_800_000_000
const row = { id: 'qk1', title: 'Fix it', pill: { text: 'waiting', tone: 'plain' }, place: 2,
  link: { to: 'entry', repository: 'queuekeeper', entry: 'qk1' }, facts: ['qk1'],
  time: { at: AT - 90, as: 'since' }, landing: ['about ', { at: AT + 60, as: 'minute' }] }
const gate = { id: 'batch', title: 'Current batch', link: { to: 'gate', repository: 'queuekeeper', gate: 'batch', round: 'r' },
  facts: ['gate', 'this Mac'], time: { at: AT - 60, as: 'since' },
  bar: { from: AT - 60, low: 60, high: 120, lateAt: AT + 60, text: ['Usually 1m–2m (', { at: AT + 60, as: 'time' }, ')'] } }
const slow = { ...gate, id: 'late', title: 'Running late',
  bar: { from: AT - 200, low: 60, high: 120, lateAt: AT - 80, text: ['Usually 1m–2m (', { at: AT - 80, as: 'time' }, ')'] } }
const of = (rows: unknown[], gates: unknown[]) => [
  { id: 'future', kind: 'unknown-kind' },
  { id: 'queue', kind: 'lists', groups: [
    { id: 'testing', heading: 'Testing', gates, rows: [], notes: [], ...(gates.length ? {} : { empty: 'Nothing is being tested.' }) },
    { id: 'next', heading: 'Up next', gates: [], rows, notes: [] }] }] as unknown as Section[]

function engine(on: On, opened: () => void = () => undefined) {
  const clock = mock.clock(on, { now: AT * 1000 })
  mock.env(on, { CLAUDE_CODE_HOST_SESSION_ID: 'local_me' })
  on('command.register', () => ({ value: { command: 'queue' } }))
  on('ui.open', () => { opened(); return { value: { isPlaced: true } } })
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  return clock
}
const ran = (stdout: string, exitCode = 0, stderr = '') =>
  ({ value: { exitCode, stdout, stderr, isStdoutTruncated: false, isStderrTruncated: false } })
const RUN = { args: '', origin: { kind: 'human' }, presentation: 'foreground' } as any
const START = { cwd: '/', surface: 'desktop', isInteractive: true } as const

test('the server is asked first, and its sections are drawn on every surface', async ($, on) => {
  const clock = engine(on)
  const asked: string[] = []
  on('process.run', (_, e) => { asked.push(e.argv.join(' ')); return ran('/src/queuekeeper/.git\n') })
  on('http.fetch', (_, e) => {
    asked.push(e.url)
    return { value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ sections: e.url.includes('session=') ? of([row], []) : of([row], [gate]) }) } }
  })
  await $.session.start(START)
  await $.command.run({ ...RUN, command: 'queue' })
  await clock.advance(10)
  expect(asked.some(one => one.includes('dashboard now'))).toBe(false)
  expect(asked).toContain('http://127.0.0.1:8750/api/r/queuekeeper/panel/queue?session=local_me')
  for (const surface of ['terminal', 'desktop', 'vscode', 'mobile'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect((await ui.find({ type: 'Text', text: /number 2 in line/ }))?.text).toMatch(/number 2 in line · lands about .* · 1m 30s/)
    expect(await ui.find({ type: 'Text', text: /gate · this Mac · 1m 0s/ })).toBeDefined()
    expect(JSON.stringify(await ui.find({ text: /Usually/ }))).toMatch(/Usually 1m–2m \(.+\)"/)
    await ui.unmount()
  }
  const small = await $.ui.mount({ ...PANE, surface: 'desktop', props: { ...PANE.props, placement: 'widget' } })
  expect((await small.find({ type: 'Text' }))?.text).toMatch(/^Queue: 1 up next · about /)
  await small.unmount()
})

test('a landing with no estimate says its time is unknown, not that it lands unknown', async ($, on) => {
  const clock = engine(on)
  const unknown = { ...row, landing: 'unknown: a bisect is under way' }
  on('process.run', () => ran('/src/queuekeeper/.git\n'))
  on('http.fetch', () => ({ value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ sections: of([unknown], []) }) } }))
  await $.session.start(START)
  await $.command.run({ ...RUN, command: 'queue' })
  await clock.advance(10)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ type: 'Text', text: /number 2 in line/ }))?.text)
    .toMatch(/number 2 in line · landing time unknown: a bisect is under way · 1m 30s/)
  await ui.unmount()
})

test('a gate past the high end of its usual range says how far over it is', async ($, on) => {
  const clock = engine(on)
  on('process.run', () => ran('/src/queuekeeper/.git\n'))
  on('http.fetch', () => ({ value: { status: 200, ok: true, headers: {}, text: JSON.stringify({ sections: of([], [slow]) }) } }))
  await $.session.start(START)
  await $.command.run({ ...RUN, command: 'queue' })
  await clock.advance(10)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(JSON.stringify(await ui.find({ text: /Usually/ }))).toMatch(/Usually 1m–2m \(.+\) · 1m over"/)
  await ui.unmount()
})

test('with no server the command answers, and a section folds', async ($, on) => {
  const clock = engine(on)
  on('process.run', (_, e) => e.argv[0] === 'git' ? ran('/src/queuekeeper/.git\n')
    : ran(JSON.stringify({ sections: e.argv.includes('--session') ? of([], []) : of([row], [gate]) })))
  on('http.fetch', () => { throw new Error('refused') })
  await $.session.start(START)
  await $.command.run({ ...RUN, command: 'queue' })
  await clock.advance(10)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /Dashboard not running/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /no entries/ })).toBeDefined()
  expect(await ui.find({ key: 'section-mine' })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /gate · this Mac/ })).toBeDefined()
  await ui.press({ key: 'section-round' })
  expect(await ui.find({ type: 'Text', text: /gate · this Mac/ })).toBeUndefined()
  await ui.press({ key: 'section-round' })
  expect(await ui.find({ type: 'Text', text: /gate · this Mac/ })).toBeDefined()
  await ui.unmount()
})

test('a failed read says so, and one after a good read keeps it', async ($, on) => {
  const clock = engine(on)
  let broken = true
  on('process.run', (_, e) => e.argv[0] === 'git' ? ran('', 128) : broken ? ran('', 2, 'the queue cannot be read')
    : ran(JSON.stringify({ sections: of([row], []) })))
  await $.session.start(START)
  await $.command.run({ ...RUN, command: 'queue' })
  await clock.advance(10)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ type: 'Text' }))?.text).toBe("The queue can't be read: the queue cannot be read")
  broken = false
  await clock.advance(30_000)
  expect(await ui.find({ type: 'Text', text: /number 2 in line/ })).toBeDefined()
  broken = true
  await clock.advance(30_000)
  expect(await ui.find({ type: 'Text', text: /number 2 in line/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /Not updated for 30s/ })).toBeDefined()
  await ui.unmount()
})

test('a value an earlier version stored is declined', async ($, on) => {
  mock.clock(on, { now: AT * 1000 })
  on('state.get', () => ({ value: { value: ['old'], version: 1 } }))
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ type: 'Text' }))?.text).toMatch(/Reading the queue/)
  await ui.unmount()
})

test('closing the pane stops the reading, and /queue starts it again', { plugins: [{ name: 'closer', register: on => {
  on('command.run', { command: 'shut' }, async $ => { await $.ui.close({ id: 'queuekeeper' }); return { text: '' } })
} }] }, async ($, on) => {
  const clock = engine(on)
  let runs = 0
  on('ui.close', () => ({ value: undefined }))
  on('process.run', (_, e) => { runs++; return e.argv[0] === 'git' ? ran('', 128) : ran(JSON.stringify({ sections: of([], []) })) })
  await $.session.start(START)
  await $.command.run({ ...RUN, command: 'queue' })
  await clock.advance(10)
  const at = runs
  expect(at > 0).toBe(true)
  await $.command.run({ ...RUN, command: 'shut' })
  await clock.advance(120_000)
  expect(runs).toBe(at)
  await $.command.run({ ...RUN, command: 'queue' })
  await clock.advance(10)
  expect(runs > at).toBe(true)
})

test('the pane opens once the session queues a landing, not before, and not once closed', { plugins: [{ name: 'closer', register: on => {
  on('command.run', { command: 'shut' }, async $ => { await $.ui.close({ id: 'queuekeeper' }); return { text: '' } })
} }] }, async ($, on) => {
  let opened = 0
  const clock = engine(on, () => { opened++ })
  on('ui.close', () => ({ value: undefined }))
  on('tool.call', () => ({ result: {} }))
  on('process.run', () => ran(JSON.stringify({ sections: of([], []) })))
  on('http.fetch', () => { throw new Error('refused') })
  await $.session.start(START)
  await $.tool.call({ tool: 'Bash', command: 'qk queue status' })
  expect(opened).toBe(0)
  await $.tool.call({ tool: 'Bash', command: 'python3 scripts/qk land --wait --json' })
  await clock.advance(10)
  expect(opened).toBe(1)
  await $.command.run({ ...RUN, command: 'shut' })
  await $.tool.call({ tool: 'Bash', command: 'qk land --wait' })
  expect(opened).toBe(1)
})
