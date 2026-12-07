export type Time = { at: number; as: string }
export type Said = string | Time | readonly (string | Time)[]
export type Target = {
  to: string; repository?: string | null; panel?: string; entry?: string; gate?: string; round?: string
  log?: string; url?: string
}
export type Row = {
  id: string; title: string; pill?: { text: string; tone: string }; link?: Target; facts?: Said[]; time?: Said
  place?: number; landing?: Said
}
export type Need = { id: string; level: string; title: string; text: string; reason?: string; time?: Said }
export type Gate = {
  id: string; title: string; link?: Target; facts?: Said[]; time?: Said; state?: string
  bar?: { from: number; low: number; high: number; lateAt: number; text: Said }
}
export type Group = {
  id: string; heading: string; summary?: string; notes?: Said[]; gates?: Gate[]; rows?: Row[]; empty?: string
}
/** One section as the dashboard describes it; a kind this pane does not know is not drawn. */
export type Section = { id: string; kind: string; summary?: Said; rows?: Need[]; groups?: Group[] }
export type Reading = {
  /** The sections of this session's entries alone, and of the whole queue. */
  mine: Section[]; all: Section[]
  /** When they were read, and the dashboard's address when it answered. */
  at: number; dashboard?: string
}
/** The last good reading, and why the last try failed if it did. */
export type Held = { reading?: Reading; fault?: string; now: number }

declare module 'claude-code' {
  interface PluginState {
    queuekeeper: { held: Shaped<Held>; closed: Shaped<string[]>; mode: Shaped<'unset' | 'open' | 'closed'> }
  }
}
