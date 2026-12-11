import type { Said } from '../types'

// What ticks on the reader's clock, said as the dashboard's page says it (static/app.js): the words for the data come
// from the sections.
export function span(seconds: number): string {
  const left = Math.max(0, Math.round(seconds))
  for (const [unit, size, below, part] of [['d', 86400, 'h', 3600], ['h', 3600, 'm', 60], ['m', 60, 's', 1]] as const) {
    if (left >= size) return `${Math.floor(left / size)}${unit} ${Math.floor((left % size) / part)}${below}`
  }
  return `${left}s`
}

/** An estimate to the nearest minute, a tie down, as lane_timing.estimate_words says one: <1m, 12m, 1h 5m. */
export function estimate(seconds: number): string {
  const whole = Math.max(0, Math.ceil(seconds / 60 - 0.5))
  if (whole < 1) return '<1m'
  if (whole < 60) return `${whole}m`
  return `${Math.floor(whole / 60)}h${whole % 60 ? ` ${whole % 60}m` : ''}`
}

/** How far past an estimate's high end a run is, "2m over", or '' until that rounds to a minute. */
export function over(seconds: number): string {
  return Math.max(0, Math.ceil(seconds / 60 - 0.5)) >= 1 ? `${estimate(seconds)} over` : ''
}

export function said(text: Said | undefined, now: number): string {
  if (text === undefined || text === null) return ''
  if (typeof text === 'string') return text
  if (Array.isArray(text)) return text.map(one => said(one, now)).join('')
  const { at, as } = text as { at: number; as: string }
  if (typeof at !== 'number') return ''
  if (as === 'since') return span(now - at)
  if (as === 'ago') return `${span(now - at)} ago`
  const when = new Date(at * 1000)
  if (as === 'time') return when.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
  // A minute is said as a time is, so that a landing and a forecast read alike in the pane; a clock keeps its seconds.
  const two = (n: number) => String(n).padStart(2, '0')
  const clock = as === 'minute' ? when.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
    : `${two(when.getHours())}:${two(when.getMinutes())}${as === 'clock' ? `:${two(when.getSeconds())}` : ''}`
  return when.toDateString() === new Date(now * 1000).toDateString()
    ? clock
    : `${when.toLocaleDateString([], { month: 'short', day: 'numeric' })} ${clock}`
}

export function landing(text: string): string {
  return /^unknown\b/.test(text) ? `landing time ${text}` : `lands ${text}`
}
