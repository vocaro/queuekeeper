import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Group, Held, Reading, Said, Section, Target } from '../types'

// Draws the sections Queuekeeper's dashboard describes as data (its developer guide, "The Now tab's sections").
// Which entries, words, order and tones is decided there.
const PANE = 'queuekeeper'
const SERVER = 'http://127.0.0.1:8750'
const SERVER_EVERY = 5_000
const COMMAND_EVERY = 30_000 // two processes a reading

const held = atom({ plugin: 'queuekeeper', key: 'held' } as const, { now: 0 }, { shape: 'held-1' })
const closed = atom({ plugin: 'queuekeeper', key: 'closed' } as const, [], { shape: 'closed-1' })
// unset until the pane first opens; closed once the person closes it, after which only /queue opens it.
const mode = atom({ plugin: 'queuekeeper', key: 'mode' } as const, 'unset', { shape: 'mode-1' })

const QUEUES = /\bqk['"]?\s+(?:land\b|queue\s+add\b)/

const TONES: Record<string, string> = { good: 'success', danger: 'error', warning: 'warning', active: 'suggestion' }

function span(seconds: number): string {
  const left = Math.max(0, Math.round(seconds))
  for (const [unit, size, below, part] of [['d', 86400, 'h', 3600], ['h', 3600, 'm', 60], ['m', 60, 's', 1]] as const) {
    if (left >= size) return `${Math.floor(left / size)}${unit} ${Math.floor((left % size) / part)}${below}`
  }
  return `${left}s`
}

// How far past an estimate's high end a run is, to the nearest minute (a tie down): "2m over", or '' until that is a minute.
function over(seconds: number): string {
  const whole = Math.ceil(seconds / 60 - 0.5)
  if (whole < 1) return ''
  const hours = Math.floor(whole / 60)
  return `${hours ? `${hours}h${whole % 60 ? ` ${whole % 60}m` : ''}` : `${whole}m`} over`
}

function said(text: Said | undefined, now: number): string {
  if (text === undefined || text === null) return ''
  if (typeof text === 'string') return text
  if (Array.isArray(text)) return text.map(one => said(one, now)).join('')
  const { at, as } = text as { at: number; as: string }
  if (typeof at !== 'number') return ''
  if (as === 'since') return span(now - at)
  if (as === 'ago') return `${span(now - at)} ago`
  const when = new Date(at * 1000)
  if (as === 'time') return when.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
  const two = (n: number) => String(n).padStart(2, '0')
  const clock = `${two(when.getHours())}:${two(when.getMinutes())}${as === 'clock' ? `:${two(when.getSeconds())}` : ''}`
  return when.toDateString() === new Date(now * 1000).toDateString()
    ? clock
    : `${when.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${clock}`
}

// An estimate that is not known says why ("unknown: ..."); one that is known says when.
function landing(text: string): string {
  return /^unknown\b/.test(text) ? `landing time ${text}` : `lands ${text}`
}

function address(link: Target, base: string): string {
  if (link.to === 'url') return link.url ?? base
  const query = (pairs: Record<string, string | undefined>) =>
    Object.entries(pairs).filter(([, v]) => v).map(([k, v]) => `${k}=${encodeURIComponent(v as string)}`).join('&')
  const place = link.repository ? `/r/${encodeURIComponent(link.repository)}/` : '/all/'
  if (link.to === 'entry') return `${base}${place}queue?${query({ entry: link.entry })}`
  if (link.to === 'gate') return `${base}${place}queue?${query({ gate: link.gate, round: link.round })}`
  if (link.to === 'log') return `${base}${place}logs?${query({ name: link.log })}`
  return base + place + (link.panel ?? 'queue')
}

const groups = (sections: Section[]): Group[] =>
  sections.filter(one => one.kind === 'lists').flatMap(one => one.groups ?? [])

async function fromServer($: EngineInterface, session: string): Promise<Reading | undefined> {
  try {
    // The server names a repository by its main checkout's folder.
    const git = await $.process.run(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'])
    const name = git.stdout.trim().replace(/\/\.git$/, '').split('/').pop()
    if (git.exitCode !== 0 || !name) return undefined
    const at = `${SERVER}/api/r/${encodeURIComponent(name)}/panel/queue`
    const [all, mine] = await Promise.all([at, `${at}?session=${encodeURIComponent(session)}`]
      .map(url => $.http.fetch(url, { timeoutMs: 10_000 })))
    if (!all?.ok || !mine?.ok) return undefined
    const of = (text: string) => (JSON.parse(text) as { sections?: Section[] }).sections
    const [whole, own] = [of(all.text), of(mine.text)]
    // One from before the sections were shared has none.
    if (!whole || !own) return undefined
    return { all: whole, mine: own, at: await $.clock.now(), dashboard: `${SERVER}/r/${encodeURIComponent(name)}/queue` }
  } catch {
    return undefined
  }
}

async function command($: EngineInterface, more: string[]): Promise<Section[]> {
  const ran = await $.process.run(['qk', 'dashboard', 'now', '--json', ...more])
  if (ran.exitCode === 0) return (JSON.parse(ran.stdout) as { sections: Section[] }).sections
  throw new Error(ran.stderr.trim().split('\n').pop()?.slice(0, 200) || 'qk dashboard now failed')
}

async function refresh($: EngineInterface): Promise<boolean> {
  const now = await $.clock.now()
  const session = (await $.env.get('CLAUDE_CODE_HOST_SESSION_ID')) || (await $.env.get('CLAUDE_CODE_SESSION_ID')) || ''
  if (!session) {
    await update($, held, () => ({ now, fault: 'This session has no ID to find its entries by.' }))
    return false
  }
  let reading = await fromServer($, session)
  try {
    reading ??= {
      all: await command($, []), mine: await command($, ['--session', session]), at: await $.clock.now(),
    }
    const found = reading
    await update($, held, () => ({ reading: found, now: found.at }))
  } catch (error) {
    const fault = error instanceof Error ? error.message : String(error)
    await update($, held, (was: Held) => ({ ...(was.reading ? { reading: was.reading } : {}), fault, now }))
  }
  return Boolean(reading?.dashboard)
}

let polling = false

async function poll($: EngineInterface): Promise<void> {
  if (polling) return
  polling = true
  try {
    while ((await read($, mode)) === 'open') {
      const served = await refresh($)
      await $.clock.sleep(served ? SERVER_EVERY : COMMAND_EVERY)
    }
  } finally {
    polling = false
  }
}

async function show($: EngineInterface): Promise<void> {
  await update($, mode, () => 'open')
  await $.ui.open({ id: PANE, title: 'Queuekeeper' })
  void poll($).catch(() => undefined)
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const started = await next(e)
    await $.command.register({ name: 'queue', description: "Show this session's merge-queue entries in a pane" })
    // A reload reopens the pane only where it was open.
    if ((await read($, mode)) === 'open') await show($)
    return started
  })

  on('tool.call', { tool: 'Bash' }, async ($, e, next) => {
    const ran = await next(e)
    if (QUEUES.test(e.command) && (await read($, mode)) === 'unset') await show($)
    return ran
  }).catch(($, e, next) => next(e))

  on('command.run', { command: 'queue' }, async $ => {
    await show($)
    return { text: 'Queuekeeper pane opened.' }
  })

  on('ui.close', { id: PANE }, async ($, e, next) => {
    const done = await next(e)
    if (e.origin.kind !== 'unload') await update($, mode, () => 'closed')
    return done
  }).catch(($, e, next) => next(e))

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button, Link, Progress } = $.ui.resolve(e)
    const { reading, fault, now: last } = await read($, held)
    const shut = await read($, closed)
    const now = last / 1000

    if (!reading) {
      return <Text color={fault ? 'warning' : undefined}>{fault ? `The queue can't be read: ${fault}` : 'Reading the queue…'}</Text>
    }
    const own = groups(reading.mine)
    const needs = reading.mine.filter(one => one.kind === 'needs').flatMap(one => one.rows ?? [])
    const testing = groups(reading.all).find(one => one.id === 'testing')
    const rows = own.flatMap(one => one.rows ?? [])
    const summary = own.filter(one => one.rows?.length).map(one => `${one.rows?.length} ${one.heading.toLowerCase()}`).join(' · ')
    const estimate = [...new Set(rows.map(row => said(row.landing, now)).filter(Boolean))]
    const mineSummary = !rows.length ? 'no entries' : estimate.length === 1 ? `${summary} · ${estimate[0]}` : summary

    if (e.props.placement === 'widget') return <Text wrap="end">{`Queue: ${mineSummary}`}</Text>

    const base = reading.dashboard ? SERVER : undefined
    const linked = (text: string, link: Target | undefined) =>
      base && link ? <Link href={address(link, base)} label={text} /> : <Text wrap="end">{text}</Text>
    const heading = (id: string, title: string, note: string, holds: boolean) => !holds ? (
      <Box>
        <Text>{title}</Text>
        <Text dimColor wrap="end">{` ${note}`}</Text>
      </Box>
    ) : (
      <Box>
        <Button
          key={`section-${id}`}
          plain
          label={`${shut.includes(id) ? '▸' : '▾'} ${title}`}
          onPress={() => update($, closed, list => list.includes(id) ? list.filter(one => one !== id) : [...list, id])}
        />
        <Text dimColor wrap="end">{` ${note}`}</Text>
      </Box>
    )
    const gates = testing?.gates ?? []

    return (
      <Box flexDirection="column" gap={1}>
        <Box justifyContent="space-between">
          <Text weight="semibold">Queuekeeper</Text>
          {reading.dashboard ? <Link href={reading.dashboard} label="Open dashboard" /> : <Text dimColor>Dashboard not running</Text>}
        </Box>
        {fault ? <Text color="warning">{`Not updated for ${span(now - reading.at / 1000)}: ${fault}`}</Text> : null}

        <Box flexDirection="column">
          {heading('mine', 'This session', mineSummary, rows.length + needs.length > 0)}
          {shut.includes('mine') ? null : (
            <Box flexDirection="column" paddingLeft={2}>
              {needs.map(need => (
                <Box flexDirection="column">
                  <Text color={need.level === 'danger' ? 'error' : 'warning'}>{`${need.title}: ${need.text}`}</Text>
                  {need.reason ? <Text dimColor>{need.reason}</Text> : null}
                </Box>
              ))}
              {own.filter(one => one.rows?.length).map(group => (
                <Box flexDirection="column">
                  <Text dimColor>{group.heading}</Text>
                  {(group.rows ?? []).map(row => (
                    <Box flexDirection="column" paddingLeft={1}>
                      <Box gap={1}>
                        <Text color={TONES[row.pill?.tone ?? '']}>{row.pill?.text ?? ''}</Text>
                        {linked(row.title, row.link)}
                      </Box>
                      <Text dimColor tabular>
                        {[
                          row.place ? `number ${row.place} in line` : '',
                          // Its own facts where no estimate is given: they hold the estimate already when one is.
                          ...(row.landing ? [landing(said(row.landing, now))] : (row.facts ?? []).map(one => said(one, now))),
                          said(row.time, now),
                        ].filter(Boolean).join(' · ')}
                      </Text>
                    </Box>
                  ))}
                </Box>
              ))}
            </Box>
          )}
        </Box>

        <Box flexDirection="column">
          {heading('round', 'Current round', gates.length ? `${gates.length} ${gates.length === 1 ? 'gate' : 'gates'} · ${testing?.rows?.length ?? 0} testing` : 'idle', gates.length + (testing?.notes?.length ?? 0) > 0)}
          {shut.includes('round') ? null : (
            <Box flexDirection="column" paddingLeft={2}>
              {(testing?.notes ?? []).map(note => <Text color="warning">{said(note, now)}</Text>)}
              {gates.map(gate => (
                <Box flexDirection="column">
                  {linked(gate.title, gate.link)}
                  <Text dimColor tabular>{[...(gate.facts ?? []), gate.time].map(one => said(one, now)).filter(Boolean).join(' · ')}</Text>
                  {gate.bar ? (
                    <Progress
                      label={`${said(gate.bar.text, now)}${over(now - gate.bar.lateAt) ? ` · ${over(now - gate.bar.lateAt)}` : ''}`}
                      value={now - gate.bar.from}
                      max={gate.bar.high}
                      color={over(now - gate.bar.lateAt) ? 'warning' : undefined}
                    />
                  ) : null}
                </Box>
              ))}
            </Box>
          )}
        </Box>
      </Box>
    )
  })
}
