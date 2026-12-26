export type Time = { at: number; as: string }
export type Said = string | Time | readonly (string | Time)[]
export type Target = {
  to: string; repository?: string | null; panel?: string; entry?: string; gate?: string; round?: string
  log?: string; url?: string
}
export type Row = {
  id: string; title: string; pill?: { text: string; tone: string }
  /** Its time with what it is, "queued 6m 50s ago", where the sections have one. */
  age?: Said
  /** Where every repository is shown, the repository it belongs to. */
  tag?: { repository: string }; link?: Target; facts?: Said[]; time?: Said
  place?: number; landing?: Said; landingBrief?: string; session?: string; state?: string; paneFacts?: Said[]
}
export type Need = {
  id: string; level: string; title: string; text: string; reason?: string; time?: Said; links?: { text: string; link: Target }[]
  repository?: string
  /** A notice that needs no one now, such as a flaky test: drawn folded under its section's quiet line. */
  quiet?: boolean
}
export type Gate = {
  id: string; title: string; link?: Target; facts?: Said[]; time?: Said; state?: string
  bar?: { from: number; low: number; high: number; lateAt: number; text: Said; usual?: string; due?: Said; brief?: string }
}
export type Group = {
  id: string; heading: string; summary?: string; notes?: Said[]; gates?: Gate[]; rows?: Row[]; empty?: string
}
/** One section as the dashboard describes it; a kind this pane does not know is not drawn. */
export type Sign = { id: string; level: string; title: string; text: string; detail?: string; link?: Target; quiet?: boolean }
export type Forecast = { heading: string; text: Said; bar?: { from: number; to: number; late: boolean } }
export type Section = {
  id: string; kind: string; summary?: Said; heading?: string; rows?: Need[]; groups?: Group[]
  level?: string; label?: string; text?: string; signs?: Sign[]; forecast?: Forecast
  /** A lists section's line about one session's entries, when the sections are one session's. */
  brief?: Said
  /** A needs section's line for its quiet rows, such as "3 flaky tests, each tracked by an issue". */
  quiet?: string
}
export type Reading = {
  verdict: Section | null
  needs: Need[]; notices: Need[]; noticeLine?: string
  mine: Row[]; mineSummary?: Said
  gates: Gate[]; notes: Said[]; roundSummary: string
  waiting: (Row & { yours: boolean; linePlace: number })[]
  waitingSummary: string; waitingRemainder: string
  here: string; repositories: Listed[]
  /** When they were read. */
  at: number
}
/** The last good reading, and why the last try failed if it did. */
/** One repository as `qk dashboard now` lists it. */
export type Listed = { name: string; level?: string; headline?: string; waiting?: number }
export type Held = { reading?: Reading; fault?: string; now: number }

declare module 'claude-code' {
  interface PluginState {
    queuekeeper: {
      held: Shaped<Held>; closed: Shaped<string[]>; mode: Shaped<'unset' | 'open' | 'closed'>
      /** '' for this session's repository, 'all', or another repository's name. */
      scope: Shaped<string>; here: Shaped<string>; repositories: Shaped<Listed[]>
    }
  }
}
