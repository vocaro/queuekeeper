import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { Group, Held, Listed, Need, Reading, Row, Section, Target } from '../types'
import * as svg from './svg'
import { landing, over, said, span } from './words'

// Draws the sections Queuekeeper's dashboard describes as data (its developer guide, "The Now tab's sections"):
// which entries, words, order and tones is decided there. The pane opens only with /queue, and draws SVG pictures
// where the app can and text alone on the terminal, which draws none.
const PANE = 'queuekeeper'
const SERVER = 'http://127.0.0.1:8750'
const SERVER_EVERY = 5_000
const COMMAND_EVERY = 30_000

const held = atom({ plugin: 'queuekeeper', key: 'held' } as const, { now: 0 }, { shape: 'held-1' })
const closed = atom({ plugin: 'queuekeeper', key: 'closed' } as const, [], { shape: 'closed-1' })
const mode = atom({ plugin: 'queuekeeper', key: 'mode' } as const, 'unset', { shape: 'mode-1' })

// Which queue the pane shows: '' this session's repository, 'all', or another repository by name. Kept across
// sessions in the store, so the choice sticks.
const scope = atom({ plugin: 'queuekeeper', key: 'scope' } as const, '', { shape: 'scope-1' })
const here = atom({ plugin: 'queuekeeper', key: 'here' } as const, '', { shape: 'here-1' })
const repositories = atom({ plugin: 'queuekeeper', key: 'repositories' } as const, [], { shape: 'repositories-1' })

/** The most waiting entries listed; the rest are counted. */
const WAITING_SHOWN = 6

const TONES: Record<string, string> = { good: 'success', danger: 'error', warning: 'warning', active: 'suggestion', unknown: 'inactive' }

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

async function sessionId($: EngineInterface): Promise<string> {
  return (await $.env.get('CLAUDE_CODE_HOST_SESSION_ID')) || (await $.env.get('CLAUDE_CODE_SESSION_ID')) || ''
}

// This session's repository, named as the server names it: by its main checkout's folder.
async function hereName($: EngineInterface): Promise<string> {
  const git = await $.process.run(['git', 'rev-parse', '--path-format=absolute', '--git-common-dir'])
  return git.exitCode === 0 ? git.stdout.trim().replace(/\/\.git$/, '').split('/').pop() ?? '' : ''
}

async function fromServer($: EngineInterface, session: string, chosen: string, name: string): Promise<Reading | undefined> {
  try {
    const place = chosen === 'all' ? 'all' : `r/${encodeURIComponent(chosen || name)}`
    if (place === 'r/') return undefined
    const at = `${SERVER}/api/${place}/panel/queue`
    const [all, mine, listed] = await Promise.all([at, `${at}?session=${encodeURIComponent(session)}`, `${SERVER}/api/repositories`]
      .map(url => $.http.fetch(url, { timeoutMs: 10_000 })))
    if (!all?.ok || !mine?.ok) return undefined
    if (listed?.ok) {
      const found = (JSON.parse(listed.text) as Listed[]).map(({ name, level, headline, waiting }) => ({ name, level, headline, waiting }))
      await update($, repositories, () => found)
    }
    const of = (text: string) => (JSON.parse(text) as { sections?: Section[] }).sections
    const [whole, own] = [of(all.text), of(mine.text)]
    if (!whole || !own) return undefined
    return { all: whole, mine: own, at: await $.clock.now(), dashboard: `${SERVER}/${place}/queue` }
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
  const session = await sessionId($)
  if (!session) {
    await update($, held, () => ({ now, fault: 'This session has no ID to find its entries by.' }))
    return false
  }
  const name = await hereName($)
  await update($, here, () => name)
  const chosen = await read($, scope)
  let reading = await fromServer($, session, chosen, name)
  try {
    if (!reading) {
      // With no server, qk reads this repository or every one, but no other one alone.
      if (chosen && chosen !== 'all' && chosen !== name) throw new Error(`showing ${chosen} alone needs the dashboard running (qk serve)`)
      const every = chosen === 'all' ? ['--all'] : []
      reading = { all: await command($, every), mine: await command($, [...every, '--session', session]), at: await $.clock.now() }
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
    const kept = await $.store.get('scope')
    if (typeof kept === 'string') await update($, scope, () => kept)
    await $.command.register({
      name: 'queue',
      description: "Show this session's merge-queue entries in a pane",
    })
    if ((await read($, mode)) === 'open') await show($)
    return started
  })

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
    const ui = $.ui.resolve(e)
    const { Box, Text, Button, Link, Progress, Select } = ui
    // The terminal's table carries Svg but draws none, so the look goes by surface.
    const Svg = e.surface !== 'terminal' && 'Svg' in ui ? ui.Svg : undefined
    const { reading, fault, now: last } = await read($, held)
    const shut = await read($, closed)
    const session = await sessionId($)
    const now = last / 1000
    const chosen = await read($, scope)
    const name = await read($, here)
    const listed = await read($, repositories)
    const picker = (
      <Select
        key="scope"
        label="Queue"
        value={chosen}
        options={[
          { value: '', label: name ? `This repository (${name})` : 'This repository' },
          { value: 'all', label: 'All repositories' },
          ...listed.filter(one => one.name !== name)
            .map(one => ({ value: one.name, label: one.waiting || one.level === 'active' ? `${one.name} · ${one.headline}` : one.name })),
          ...(chosen && chosen !== 'all' && chosen !== name && !listed.some(one => one.name === chosen) ? [{ value: chosen, label: chosen }] : []),
        ]}
        onSelect={value => {
          void (async () => {
            await update($, scope, () => value)
            // The last reading was of another queue: show none until this one is read.
            await update($, held, (was: Held) => ({ now: was.now }))
            await $.store.set('scope', value)
            await refresh($)
          })()
        }}
      />
    )

    if (!reading) {
      return (
        <Box flexDirection="column" gap={1}>
          {picker}
          <Text color={fault ? 'warning' : undefined}>{fault ? `The queue can't be read: ${fault}` : 'Reading the queue…'}</Text>
        </Box>
      )
    }

    const verdict = reading.all.find(one => one.kind === 'verdict')
    const own = groups(reading.mine)
    const needed = reading.mine.filter(one => one.kind === 'needs')
    const needs = needed.flatMap(one => one.rows ?? []).filter(one => !one.quiet)
    const notices = needed.flatMap(one => one.rows ?? []).filter(one => one.quiet)
    // A server from before quiet rows says no line for them: then they are drawn as the rest are.
    const noticeLine = needed.map(one => one.quiet).find(Boolean)
    if (!noticeLine) needs.push(...notices.splice(0))
    const testing = groups(reading.all).find(one => one.id === 'testing')
    const waiting = groups(reading.all).find(one => one.id === 'next')
    const rows = own.flatMap(one => one.rows ?? [])
    const gates = testing?.gates ?? []
    // A server from before the sections had a brief says the queue's own summary.
    const lists = reading.mine.find(one => one.kind === 'lists')
    const mineSummary = said(lists?.brief ?? lists?.summary, now)

    const base = reading.dashboard ? SERVER : undefined
    // The desktop app opens a link of https alone; the dashboard's own address is drawn there as text.
    const opens = (href: string) => e.surface === 'terminal' || href.startsWith('https:')
    const linked = (text: string, link: Target | undefined, bold = false) => {
      const href = link && (link.to === 'url' ? link.url : base && address(link, base))
      return href && opens(href) ? <Link href={href} label={text} /> : <Text weight={bold ? 'semibold' : undefined} wrap="end">{text}</Text>
    }
    // Where a need is and when, with the links it has that this surface opens.
    const where = (need: Need) => {
      const said_ = [need.repository, said(need.time, now)].filter(Boolean).join(' · ')
      const links = (need.links ?? []).flatMap(one => {
        const href = one.link.to === 'url' ? one.link.url : base && address(one.link, base)
        return href && opens(href) ? [<Link href={href} label={one.text} />] : []
      })
      return said_ || links.length ? <Box gap={1}>{said_ ? <Text dimColor>{said_}</Text> : null}{links}</Box> : null
    }
    // The notices fold closed until opened, unlike the sections, which fold open.
    const noticesOpen = shut.includes('notices:open')
    const noticeRow = (need: Need) => (
      <Box flexDirection="column" paddingLeft={Svg ? 1 : 2}>
        <Text wrap="end">{need.text}</Text>
        {where(need)}
      </Box>
    )
    const heading = (id: string, title: string, note: string, holds: boolean) => (
      <Box>
        {/* A heading with nothing to fold is a Button too, so that every title starts where the others do. */}
        <Button
          key={`section-${id}`}
          plain
          label={holds ? `${shut.includes(id) ? '▸' : '▾'} ${title}` : title}
          onPress={() => holds ? update($, closed, list => (list.includes(id) ? list.filter(one => one !== id) : [...list, id])) : undefined}
        />
        <Text dimColor wrap="end">{` ${note}`}</Text>
      </Box>
    )
    const card = (row: Row) => (
      <Box flexDirection="column" borderStyle="round" borderColor={TONES[row.pill?.tone ?? '']} paddingX={1}>
        <Box gap={1}>
          <Text color={TONES[row.pill?.tone ?? '']} weight="semibold">{row.pill?.text ?? ''}</Text>
          {linked(row.title, row.link)}
        </Box>
        <Text dimColor tabular>
          {[
            row.place ? `number ${row.place} in line` : '',
            ...(row.landing ? [landing(said(row.landing, now))] : (row.facts ?? []).map(one => said(one, now))),
            said(row.age ?? row.time, now),
          ].filter(Boolean).join(' · ')}
        </Text>
      </Box>
    )
    const plainRow = (row: Row) => (
      <Box flexDirection="column" paddingLeft={1}>
        <Box gap={1}>
          <Text color={TONES[row.pill?.tone ?? '']}>{row.pill?.text ?? ''}</Text>
          {linked(row.title, row.link)}
        </Box>
        <Text dimColor tabular>
          {[
            row.place ? `number ${row.place} in line` : '',
            ...(row.landing ? [landing(said(row.landing, now))] : (row.facts ?? []).map(one => said(one, now))),
            said(row.age ?? row.time, now),
          ].filter(Boolean).join(' · ')}
        </Text>
      </Box>
    )
    const waitingRows = waiting?.rows ?? []

    return (
      <Box flexDirection="column" gap={1}>
        <Box justifyContent="space-between" alignItems="center">
          {picker}
          <Text dimColor>{`Read at ${said({ at: reading.at / 1000, as: 'time' }, now)} · every ${(reading.dashboard ? SERVER_EVERY : COMMAND_EVERY) / 1000}s`}</Text>
        </Box>
        {fault ? <Text color="warning">{`Not updated for ${span(now - reading.at / 1000)}: ${fault}`}</Text> : null}

        {verdict && Svg ? (
          <Box flexDirection="column" borderStyle="round" borderColor={TONES[svg.tone(verdict.level)] ?? 'inactive'} paddingX={1}>
            <Text color={TONES[svg.tone(verdict.level)]} weight="semibold">{`● ${verdict.label ?? ''}`}</Text>
            <Text dimColor wrap="end">{said(verdict.summary, now)}</Text>
            {verdict.forecast?.bar ? (() => {
              const { from, to, late } = verdict.forecast.bar
              const words = said(verdict.forecast.text, now)
              const bar = svg.share((now - from) / Math.max(1, to - from), late, 6, words)
              return (
                <Box flexDirection="column" marginTop={1}>
                  <Svg source={bar.source} height={bar.height} alt={words} isInteractive />
                  <Box marginTop={1}><Text dimColor>{words}</Text></Box>
                </Box>
              )
            })() : null}
          </Box>
        ) : null}
        {verdict && !Svg ? <Text color={TONES[svg.tone(verdict.level)]}>{`${verdict.label}: ${said(verdict.summary, now)}`}</Text> : null}

        {needs.length ? (
          <Box flexDirection="column" gap={Svg ? 1 : 0}>
            {needs.map(need => Svg ? (
              <Box flexDirection="column" borderStyle="round" borderColor={need.level === 'danger' ? 'error' : 'warning'} paddingX={1}>
                <Text color={need.level === 'danger' ? 'error' : 'warning'} weight="semibold">{need.title}</Text>
                <Text wrap="end">{need.text}</Text>
                {need.reason ? <Text dimColor>{need.reason}</Text> : null}
                {where(need)}
              </Box>
            ) : (
              <Box flexDirection="column">
                <Text color={need.level === 'danger' ? 'error' : 'warning'}>{`${need.title}: ${need.text}`}</Text>
                {need.reason ? <Text dimColor>{need.reason}</Text> : null}
              </Box>
            ))}
          </Box>
        ) : null}

        {notices.length && noticeLine ? (
          <Box flexDirection="column" gap={noticesOpen && Svg ? 1 : 0}>
            <Button
              key="notices"
              plain
              label={`${noticesOpen ? '▾' : '▸'} ${noticeLine}`}
              onPress={() => update($, closed, list => (list.includes('notices:open') ? list.filter(one => one !== 'notices:open') : [...list, 'notices:open']))}
            />
            {noticesOpen ? notices.map(noticeRow) : null}
          </Box>
        ) : null}

        <Box flexDirection="column" gap={Svg ? 1 : 0}>
          {heading('mine', 'This session', mineSummary, rows.length > 0)}
          {shut.includes('mine') || !rows.length ? null : (
            <Box flexDirection="column" gap={Svg ? 1 : 0} paddingLeft={Svg ? 0 : 2}>
              {own.filter(one => one.rows?.length).flatMap(group => (group.rows ?? []).map(row => (Svg ? card(row) : plainRow(row))))}
            </Box>
          )}
        </Box>

        <Box flexDirection="column" gap={Svg ? 1 : 0}>
          {heading('round', 'Current round', [gates.length ? `${gates.length} ${gates.length === 1 ? 'gate' : 'gates'}` : '', testing?.rows?.length ? `${testing.rows.length} testing` : ''].filter(Boolean).join(' · ') || 'idle', gates.length + (testing?.notes?.length ?? 0) > 0)}
          {shut.includes('round') ? null : (
            <Box flexDirection="column" gap={Svg ? 1 : 0} paddingLeft={Svg ? 0 : 2}>
              {(testing?.notes ?? []).map(note => <Text color="warning">{said(note, now)}</Text>)}
              {gates.map(gate => Svg ? (
                (() => {
                  // How long it has run stands across from its title, over the bar; under the bar its facts, and
                  // across from them when it should be done.
                  const facts = <Text dimColor wrap="end">{(gate.facts ?? []).map(one => said(one, now)).filter(Boolean).join(' · ')}</Text>
                  const drawn = svg.gate(gate, now)
                  // Framed as the cards above it are, each gate apart from the next.
                  const frame = { flexDirection: 'column', borderStyle: 'round', borderColor: drawn?.late ? 'warning' : 'inactive', paddingX: 1 } as const
                  if (!drawn) return <Box {...frame}>{linked(gate.title, gate.link, true)}{facts}</Box>
                  const tone = { color: drawn.late ? 'warning' : undefined } as const
                  return (
                    <Box {...frame}>
                      <Box justifyContent="space-between" gap={2}>
                        {linked(gate.title, gate.link, true)}
                        <Box flexShrink={0}><Text {...tone} weight="semibold" tabular>{drawn.ran}</Text></Box>
                      </Box>
                      <Box flexDirection="column" marginTop={1}>
                        <Svg source={drawn.bar.source} height={drawn.bar.height} alt={[`${gate.title}: ${drawn.ran}`, drawn.then, ...(gate.facts ?? []).map(one => said(one, now))].filter(Boolean).join(', ')} isInteractive />
                        <Box justifyContent="space-between" gap={2} marginTop="xs">
                          <Box flexShrink={1}><Text dimColor wrap="end">{gate.bar?.brief ?? ''}</Text></Box>
                          <Box flexShrink={0}><Text {...tone} dimColor={!drawn.late}>{drawn.then}</Text></Box>
                        </Box>
                      </Box>
                    </Box>
                  )
                })()
              ) : (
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

        {Svg && waitingRows.length ? (
          <Box flexDirection="column" gap={1}>
            {heading('line', 'Waiting', `${waitingRows.length} in line`, true)}
            {shut.includes('line') ? null : (
              // One line an entry, in the order it is taken: its place, its subject, and whose it is.
              <Box flexDirection="column">
                {waitingRows.slice(0, WAITING_SHOWN).map((row, i) => {
                  const mine = row.session === session
                  return (
                    <Box key={`waiting-${row.id}`} justifyContent="space-between" gap={2}>
                      <Box flexShrink={1} gap={1}>
                        <Text dimColor tabular>{String(row.place ?? i + 1)}</Text>
                        <Text color={mine ? 'suggestion' : undefined} weight={mine ? 'semibold' : undefined} wrap="truncate-end">{row.title}</Text>
                      </Box>
                      <Box flexShrink={0}>
                        <Text color={mine ? 'suggestion' : undefined} dimColor={!mine}>{mine ? 'yours' : row.tag?.repository ?? ''}</Text>
                      </Box>
                    </Box>
                  )
                })}
                {waitingRows.length > WAITING_SHOWN ? <Text dimColor>{`and ${waitingRows.length - WAITING_SHOWN} more`}</Text> : null}
              </Box>
            )}
          </Box>
        ) : null}
      </Box>
    )
  })
}
