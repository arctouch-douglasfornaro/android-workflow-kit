export type LiveEvent = { at: number; kind: string; role: string | null; text: string }
export type LiveRun = {
  key: string
  ticket: string
  state: string
  stage: string
  stageAt: number
  action: string
  ended: string
  at: number
  events: LiveEvent[]
}

declare module 'claude-code' {
  interface PluginState {
    'aw-live': { run: Shaped<LiveRun | null>; tick: Shaped<number> }
  }
}
