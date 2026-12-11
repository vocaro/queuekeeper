import type { On } from 'claude-code'
import { expect, mock, test } from 'claude-code/testing'
import type { Section } from '../types'

const PANE = {
  plugin: 'queuekeeper', component: 'Pane', requestId: 'queuekeeper',
  props: { title: 'Queuekeeper', isFocused: false, bodyColumns: 60, placement: 'dock',
    scroll: { offset: 0, bodyRows: 40 }, view: {} },
} as const
const AT = 1_800_000_000
const row = { id: 'qk1', title: 'Fix it', pill: { text: 'waiting', tone: 'plain' }, place: 2, session: 'local_me',
  link: { to: 'entry', repository: 'queuekeeper', entry: 'qk1' }, facts: ['qk1'],
  time: { at: AT - 90, as: 'since' }, age: ['queued ', { at: AT - 90, as: 'ago' }], landing: ['about ', { at: AT + 60, as: 'minute' }] }
const other = { ...row, id: 'qk2', title: 'Theirs', place: 1, session: 'local_other' }
const bar = (from: number, lateAt: number) => ({ from, low: 60, high: 120, lateAt,
  text: ['Usually 1m–2m (', { at: lateAt, as: 'time' }, ')'], usual: 'usually 1–2m', due: ['ends ~', { at: lateAt, as: 'time' }] })
const gate = { id: 'batch', title: 'Current batch', link: { to: 'gate', repository: 'queuekeeper', gate: 'batch', round: 'r' },
  facts: ['gate', 'this Mac'], time: { at: AT - 60, as: 'since' }, bar: bar(AT - 180, AT - 60 + 120) }
const slow = { ...gate, id: 'late', title: 'Running late', bar: bar(AT - 200, AT - 80) }
const verdict = { id: 'verdict', kind: 'verdict', level: 'ok', label: 'All good', summary: 'Testing 1 entry.', text: 'All is well.',
  signs: [], forecast: { heading: 'Forecast', text: ['Clears about ', { at: AT + 600, as: 'time' }], bar: { from: AT - 60, to: AT + 600, late: false } } }
const of = (rows: unknown[], gates: unknown[], brief?: unknown) => [
  verdict,
  { id: 'future', kind: 'unknown-kind' },
  { id: 'queue', kind: 'lists', ...(brief === undefined ? {} : { brief }), summary: `0 testing · ${rows.length} waiting`, groups: [
    { id: 'testing', heading: 'Testing now', gates, rows: [], notes: [], ...(gates.length ? {} : { empty: 'Nothing is being tested.' }) },
    { id: 'next', heading: 'Waiting', gates: [], rows, notes: [] }] }] as unknown as Section[]

type Answer = (_: unknown, e: any) => any
function engine(on: On, answers: { fetch?: Answer; run?: Answer; opened?: () => void } = {}) {
  const clock = mock.clock(on, { now: AT * 1000 })
  mock.env(on, { CLAUDE_CODE_HOST_SESSION_ID: 'local_me' })
  mock.store(on)
  on('command.register', () => ({ value: { command: 'queue' } }))
  on('ui.open', () => { answers.opened?.(); return { value: { isPlaced: true } } })
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('http.fetch', answers.fetch ?? (() => { throw new Error('refused') }))
  on('process.run', answers.run ?? ((_, e) => e.argv[0] === 'git' ? ran('/src/queuekeeper/.git\n') : ran(JSON.stringify({ sections: of([row], [gate]) }))))
  return clock
}
const ran = (stdout: string, exitCode = 0, stderr = '') =>
  ({ value: { exitCode, stdout, stderr, isStdoutTruncated: false, isStderrTruncated: false } })
const served = (sections: (url: string) => Section[], listed: unknown[] = []): Answer => (_, e) => ({ value: {
  status: 200, ok: true, headers: {},
  text: JSON.stringify(e.url.endsWith('/api/repositories') ? listed : { sections: sections(e.url) }) } })
const RUN = { args: '', origin: { kind: 'human' }, presentation: 'foreground' } as any
const START = { cwd: '/', surface: 'desktop', isInteractive: true } as const

async function opened($: any, clock: { advance: (ms: number) => Promise<unknown> }) {
  await $.session.start(START)
  await $.command.run({ ...RUN, command: 'queue' })
  await clock.advance(10)
}

test('the server is asked first, and its sections are drawn on every surface', async ($, on) => {
  const asked: string[] = []
  const clock = engine(on, { fetch: (_, e) => { asked.push(e.url); return served(url => url.includes('session=') ? of([row], [], '1 waiting') : of([row], [gate]))(_, e) } })
  await opened($, clock)
  expect(asked).toContain('http://127.0.0.1:8750/api/r/queuekeeper/panel/queue?session=local_me')
  for (const surface of ['terminal', 'desktop', 'vscode', 'mobile'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect((await ui.find({ type: 'Text', text: /number 2 in line/ }))?.text).toMatch(/number 2 in line · lands about .* · queued 1m 30s ago/)
    expect(await ui.find({ type: 'Text', text: /^ 1 waiting$/ })).toBeDefined()
    await ui.unmount()
  }
})

test('the app draws pictures where it can, and the terminal text alone', async ($, on) => {
  const clock = engine(on)
  await opened($, clock)
  for (const surface of ['desktop', 'mobile'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    const pictures = JSON.stringify(await ui.findAll({ type: 'Svg' }))
    expect(pictures).toMatch(/Clears about/)
    expect(pictures).toMatch(/usually 1–2m/)
    expect(await ui.find({ type: 'Text', text: /^● All good$/ })).toBeDefined()
    expect((await ui.find({ type: 'Text', text: /^3m in$/ }))).toBeDefined()
    expect((await ui.find({ type: 'Text', text: /^ends ~/ }))).toBeDefined()
    await ui.unmount()
  }
  const terminal = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await terminal.findAll({ type: 'Svg' })).toEqual([])
  expect(await terminal.find({ type: 'Text', text: /^All good: Testing 1 entry\.$/ })).toBeDefined()
  expect(JSON.stringify(await terminal.find({ text: /Usually/ }))).toMatch(/Usually 1m–2m \(.+\)"/)
  await terminal.unmount()
})

test('the pane says when it read the queue and how often, and counts what it holds in good English', async ($, on) => {
  const clock = engine(on, { run: (_, e) => e.argv[0] === 'git' ? ran('/src/queuekeeper/.git\n') : ran(JSON.stringify({ sections: of([row], []) })) })
  await opened($, clock)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /^Read at .+ · every 30s$/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /^ ?1 in line$/ })).toBeDefined()
  await ui.unmount()
})

test('an entry testing before its gate is listed is no idle round', async ($, on) => {
  const early = of([], []) as any
  early[2].groups[0].rows = [row]
  const clock = engine(on, { run: (_, e) => e.argv[0] === 'git' ? ran('/src/queuekeeper/.git\n') : ran(JSON.stringify({ sections: early })) })
  await opened($, clock)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /^ 1 testing$/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /^ idle$/ })).toBeUndefined()
  await ui.unmount()
})

test('a gate past the high end of its usual range says how far over it is', async ($, on) => {
  const clock = engine(on, { run: (_, e) => e.argv[0] === 'git' ? ran('/src/queuekeeper/.git\n') : ran(JSON.stringify({ sections: of([], [slow]) })) })
  await opened($, clock)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /^3m in$/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /^1m over$/ })).toBeDefined()
  await ui.unmount()
  const terminal = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(JSON.stringify(await terminal.find({ text: /Usually/ }))).toMatch(/Usually 1m–2m \(.+\) · 1m over"/)
  await terminal.unmount()
})

test('a landing with no estimate says its time is unknown, not that it lands unknown', async ($, on) => {
  const unknown = { ...row, landing: 'unknown: a bisect is under way' }
  const clock = engine(on, { run: (_, e) => e.argv[0] === 'git' ? ran('/src/queuekeeper/.git\n') : ran(JSON.stringify({ sections: of([unknown], []) })) })
  await opened($, clock)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ type: 'Text', text: /number 2 in line/ }))?.text)
    .toMatch(/number 2 in line · landing time unknown: a bisect is under way · queued 1m 30s ago/)
  await ui.unmount()
})

test('flaky tests fold under one line, closed, and open to each one\'s repository, age and issue', async ($, on) => {
  const flaky = { id: 'f', level: 'notice', title: 'Flaky', text: 'tests.test_a.A.test_one', quiet: true, repository: 'queuekeeper',
    time: { at: AT - 7200, as: 'ago' }, links: [{ text: 'Issue 7', link: { to: 'url', url: 'https://github.com/o/r/issues/7' } }] }
  const back = { id: 'b', level: 'warning', title: 'Came back', text: 'Fix it', repository: 'queuekeeper', time: { at: AT - 60, as: 'ago' },
    links: [{ text: 'Entry', link: { to: 'entry', repository: 'queuekeeper', entry: 'qk1' } }] }
  const needs = { id: 'attention', kind: 'needs', heading: 'Needs attention', summary: '2 items', rows: [back, flaky],
    quiet: '1 flaky test tracked by an issue' }
  const clock = engine(on, { fetch: served(() => [...of([row], []), needs] as unknown as Section[]) })
  await opened($, clock)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /^Came back$/ })).toBeDefined()
  // The dashboard's own address is no link the desktop app opens.
  expect(await ui.find({ type: 'Link', text: /Entry/ })).toBeUndefined()
  expect((await ui.find({ key: 'notices' }))?.text).toMatch(/▸ 1 flaky test tracked by an issue/)
  expect(await ui.find({ type: 'Text', text: /tests\.test_a/ })).toBeUndefined()
  await ui.press({ key: 'notices' })
  expect(await ui.find({ type: 'Text', text: /^tests\.test_a\.A\.test_one$/ })).toBeDefined()
  expect(await ui.find({ type: 'Text', text: /^queuekeeper · 2h 0m ago$/ })).toBeDefined()
  expect(JSON.stringify(await ui.find({ type: 'Link' }))).toMatch(/https:\/\/github\.com\/o\/r\/issues\/7/)
  await ui.press({ key: 'notices' })
  expect(await ui.find({ type: 'Text', text: /tests\.test_a/ })).toBeUndefined()
  await ui.unmount()
})

test('the waiting line lists each entry in order and marks this session\'s', async ($, on) => {
  const clock = engine(on, { run: (_, e) => e.argv[0] === 'git' ? ran('/src/queuekeeper/.git\n') : ran(JSON.stringify({ sections: of([other, row], []) })) })
  await opened($, clock)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /^ ?2 in line$/ })).toBeDefined()
  const mine = await ui.find({ key: `waiting-${row.id}` })
  expect(JSON.stringify(mine)).toMatch(/"2".*"Fix it".*"yours"/)
  expect(JSON.stringify(await ui.find({ key: `waiting-${other.id}` }))).not.toMatch(/yours/)
  await ui.unmount()
})

test('with no server the command answers, and a section folds', async ($, on) => {
  const clock = engine(on, { run: (_, e) => e.argv[0] === 'git' ? ran('/src/queuekeeper/.git\n')
    : ran(JSON.stringify({ sections: e.argv.includes('--session') ? of([], [], 'no entries') : of([row], [gate]) })) })
  await opened($, clock)
  const ui = await $.ui.mount({ ...PANE, surface: 'terminal' })
  expect(await ui.find({ type: 'Text', text: /Dashboard not running/ })).toBeUndefined()
  expect(await ui.find({ type: 'Text', text: /no entries/ })).toBeDefined()
  // With nothing to fold its title has no fold mark, but stands where the others do.
  expect((await ui.find({ key: 'section-mine' }))?.text).toBe('This session')
  expect(await ui.find({ type: 'Text', text: /gate · this Mac/ })).toBeDefined()
  await ui.press({ key: 'section-round' })
  expect(await ui.find({ type: 'Text', text: /gate · this Mac/ })).toBeUndefined()
  await ui.press({ key: 'section-round' })
  expect(await ui.find({ type: 'Text', text: /gate · this Mac/ })).toBeDefined()
  await ui.unmount()
})

test('the dropdown lists the server\'s repositories and reads the one chosen', async ($, on) => {
  const asked: string[] = []
  const listed = [{ name: 'queuekeeper', level: 'idle', headline: 'Idle', waiting: 0 }, { name: 'mpm', level: 'active', headline: 'Testing 1 entry', waiting: 1 }]
  const clock = engine(on, { fetch: (_, e) => { asked.push(e.url); return served(() => of([row], [gate]), listed)(_, e) } })
  await opened($, clock)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  const picker = JSON.stringify(await ui.find({ key: 'scope' }))
  expect(picker).toMatch(/This repository \(queuekeeper\)/)
  expect(picker).toMatch(/All repositories/)
  expect(picker).toMatch(/mpm · Testing 1 entry/)
  await ui.select({ key: 'scope', value: 'mpm' })
  expect(asked).toContain('http://127.0.0.1:8750/api/r/mpm/panel/queue?session=local_me')
  await ui.select({ key: 'scope', value: 'all' })
  expect(asked).toContain('http://127.0.0.1:8750/api/all/panel/queue')
  await ui.unmount()
})

test('with no server the dropdown offers this repository and All, which runs qk with --all', async ($, on) => {
  const runs: string[] = []
  const clock = engine(on, { run: (_, e) => {
    runs.push(e.argv.join(' '))
    return e.argv[0] === 'git' ? ran('/src/queuekeeper/.git\n') : ran(JSON.stringify({ sections: of([row], [gate]) }))
  } })
  await opened($, clock)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  const picker = JSON.stringify(await ui.find({ key: 'scope' }))
  expect(picker).toMatch(/All repositories/)
  expect(picker).not.toMatch(/mpm/)
  await ui.select({ key: 'scope', value: 'all' })
  expect(runs).toContain('qk dashboard now --json --all --session local_me')
  await ui.unmount()
})

test('a failed read says so, and one after a good read keeps it', async ($, on) => {
  let broken = true
  const clock = engine(on, { run: (_, e) => e.argv[0] === 'git' ? ran('', 128) : broken ? ran('', 2, 'the queue cannot be read')
    : ran(JSON.stringify({ sections: of([row], []) })) })
  await opened($, clock)
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /^The queue can't be read: the queue cannot be read$/ })).toBeDefined()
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
  mock.env(on, { CLAUDE_CODE_HOST_SESSION_ID: 'local_me' })
  on('state.get', () => ({ value: { value: ['old'], version: 1 } }))
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /Reading the queue/ })).toBeDefined()
  await ui.unmount()
})

test('closing the pane stops the reading, and /queue starts it again', { plugins: [{ name: 'closer', register: on => {
  on('command.run', { command: 'shut' }, async $ => { await $.ui.close({ id: 'queuekeeper' }); return { text: '' } })
} }] }, async ($, on) => {
  let runs = 0
  const clock = engine(on, { run: (_, e) => { runs++; return e.argv[0] === 'git' ? ran('', 128) : ran(JSON.stringify({ sections: of([], []) })) } })
  on('ui.close', () => ({ value: undefined }))
  await opened($, clock)
  const at = runs
  expect(at > 0).toBe(true)
  await $.command.run({ ...RUN, command: 'shut' })
  await clock.advance(120_000)
  expect(runs).toBe(at)
  await $.command.run({ ...RUN, command: 'queue' })
  await clock.advance(10)
  expect(runs > at).toBe(true)
})

test('queuing work never opens the pane: only /queue does', async ($, on) => {
  let shown = 0
  const clock = engine(on, { opened: () => { shown++ } })
  on('tool.call', () => ({ result: {} }))
  await $.session.start(START)
  await $.tool.call({ tool: 'Bash', command: 'python3 scripts/qk land --wait --json' })
  await $.tool.call({ tool: 'Bash', command: 'qk queue add' })
  await clock.advance(10)
  expect(shown).toBe(0)
  await $.command.run({ ...RUN, command: 'queue' })
  expect(shown).toBe(1)
})
