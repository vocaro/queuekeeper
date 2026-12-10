import type { Gate, Row } from '../types'
import { estimate, over, said } from './words'

// The pane's pictures, where the app draws SVG (not the terminal). The desktop app scales a picture to the pane's
// width, so a picture holds no words of its own but those drawn at a fixed size; a bar either stretches sideways
// alone (its height fixed by the Svg element) or is laid out in percentages with no viewBox. The waiting chips
// keep their own size. Mid-tone colors read on light and dark, since a plugin cannot tell which the app shows.
const ACROSS = 1000

const esc = (text: string) =>
  text.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;')

const STYLE = `<style>
.track{fill:#8b949e;fill-opacity:.22}.band{fill:#8b949e;fill-opacity:.5}
.active{fill:#2f81f7}.warning{fill:#d29922}.now{stroke:#8b949e;stroke-width:2}
.chip{fill:none;stroke:#8b949e;stroke-width:1.2}
.brace{stroke:#8b949e;stroke-width:1.5;stroke-linecap:round}.label{font-weight:400;font-size:11.5px}
text{font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif;font-size:11px;font-weight:600;fill:#8b949e}
.on{fill:#fff}
</style>`

/** A bar's picture and the height to draw it at, in CSS pixels. */
export type Bar = { source: string; height: number }

const stretched = (height: number, body: string, tip: string): Bar => ({
  height,
  source: `<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="${height}" viewBox="0 0 ${ACROSS} ${height}" preserveAspectRatio="none">${STYLE}<title>${esc(tip)}</title>${body}</svg>`,
})

/** The dashboard's tones and levels, as one word: good, danger, warning, active or unknown. */
export function tone(level: string | undefined): string {
  if (level === 'ok' || level === 'good') return 'good'
  if (level === 'danger' || level === 'error') return 'danger'
  if (level === 'warning' || level === 'notice') return 'warning'
  if (level === 'active') return 'active'
  return 'unknown'
}

/** A bar filled to a share (0 to 1). */
export function share(done: number, late: boolean, height: number, tip: string): Bar {
  const width = ACROSS * Math.min(1, Math.max(0.01, done))
  return stretched(height, `<rect class="track" x="0" y="0" width="${ACROSS}" height="${height}" rx="${height / 2}"/>`
    + `<rect class="${late ? 'warning' : 'active'}" x="0" y="0" width="${width}" height="${height}" rx="${height / 2}"/>`, tip)
}

/**
 * A gate's run against what it usually takes: the time so far filled, the usual range a gray band with a bracket
 * under it and its words (the bar's usual) centered beneath. Drawn in percentages with no viewBox, so it is the
 * pane's width and its words keep their own size. With the words for the line under it: how long it has run, and
 * when it is due (the bar's due) or, once late, how far over it is.
 */
export function gate(one: Gate, now: number): { bar: Bar; ran: string; then: string; late: boolean } | undefined {
  const bar = one.bar
  if (!bar) return undefined
  const ran = Math.max(0, now - bar.from)
  const late = over(now - bar.lateAt) !== ''
  const most = Math.max(bar.high * 1.2, ran * 1.05, 60)
  const at = (seconds: number) => Math.min(100, (seconds / most) * 100)
  const [low, high] = [at(bar.low), at(Math.max(bar.high, bar.low + most / 100))]
  const middle = (low + high) / 2
  const words = { ran: `${estimate(ran)} in`, then: late ? over(now - bar.lateAt) : said(bar.due, now), late }
  const height = bar.usual ? 32 : 8
  let body = `<rect class="track" x="0" y="0" width="100%" height="8" rx="4"/>`
    + `<rect class="band" x="${low}%" y="0" width="${high - low}%" height="8"/>`
    + `<rect class="${late ? 'warning' : 'active'}" x="0" y="0" width="${Math.max(1.5, at(ran))}%" height="8" rx="4"/>`
  if (bar.usual) {
    body += `<line class="brace" x1="${low}%" y1="10" x2="${low}%" y2="15"/>`
      + `<line class="brace" x1="${low}%" y1="15" x2="${high}%" y2="15"/>`
      + `<line class="brace" x1="${high}%" y1="10" x2="${high}%" y2="15"/>`
      + `<text class="label" x="${middle}%" y="29" text-anchor="${middle > 88 ? 'end' : middle < 12 ? 'start' : 'middle'}">${esc(bar.usual)}</text>`
  }
  const tip = [one.title, words.ran, bar.usual].filter(Boolean).join(', ')
  return {
    ...words,
    bar: {
      height,
      source: `<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="${height}">${STYLE}<title>${esc(tip)}</title>${body}</svg>`,
    },
  }
}

/** The line of waiting entries, one chip each in order, this session's filled, at its own size. */
export function line(rows: Row[], session: string, now: number): { source: string; width: number; height: number } {
  const size = 22
  const gap = 5
  const most = 12
  const shown = rows.length > most ? rows.slice(0, most - 1) : rows
  let body = ''
  shown.forEach((row, i) => {
    const mine = row.session === session
    const cx = i * (size + gap)
    const tip = `${row.place ? `#${row.place} ` : ''}${row.title}${row.landing ? ` — ${said(row.landing, now)}` : ''}${mine ? ' (this session)' : ''}`
    body += `<g><title>${esc(tip)}</title>`
    body += mine
      ? `<rect class="active" x="${cx}" y="1" width="${size}" height="${size}" rx="6"/>`
      : `<rect class="chip" x="${cx + 0.6}" y="1.6" width="${size - 1.2}" height="${size - 1.2}" rx="6"/>`
    body += `<text class="${mine ? 'on' : ''}" x="${cx + size / 2}" y="${size / 2 + 5}" text-anchor="middle">${row.place ?? i + 1}</text></g>`
  })
  let width = shown.length * (size + gap)
  if (shown.length < rows.length) {
    body += `<text x="${width + 2}" y="${size / 2 + 5}">+${rows.length - shown.length}</text>`
    width += 28
  }
  const height = size + 2
  return {
    width, height,
    source: `<svg xmlns="http://www.w3.org/2000/svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}">${STYLE}${body}</svg>`,
  }
}
