import { atom, read, update } from 'claude-code'
import type { Register } from 'claude-code'

import type { LiveEvent, LiveRun } from '../types'

// The android-workflow driver writes `~/.cache/android-workflow/live/<key>.json` (the run's current step)
// and `<key>.jsonl` (its events). This mod only reads them: no model call, no tokens.
const PANE = 'aw-live'
const ENDED_SHOWN_MS = 15 * 60 * 1000
const TAIL_BYTES = 65536
const FRAMES = '⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏'
const GLYPH: Record<string, string> = { start: '●', end: '✓', question: '?', answer: '↳', finish: '■' }

const runAtom = atom({ plugin: 'aw-live', key: 'run' } as const, null as LiveRun | null, { shape: 'run-1' })
const tickAtom = atom({ plugin: 'aw-live', key: 'tick' } as const, 0, { shape: 'tick-1' })

const belongs = (folder: string, path: unknown): boolean =>
  typeof path === 'string' && path !== '' &&
  (folder === path || folder.startsWith(path + '/') || path.startsWith(folder + '/'))

const elapsed = (ms: number): string => {
  const s = Math.max(0, Math.floor(ms / 1000))
  if (s < 60) return `${s}s`
  if (s < 3600) return `${Math.floor(s / 60)}m${String(s % 60).padStart(2, '0')}s`
  return `${Math.floor(s / 3600)}h${String(Math.floor(s / 60) % 60).padStart(2, '0')}m`
}

const clock = (at: number): string => {
  const d = new Date(at * 1000)
  return [d.getHours(), d.getMinutes(), d.getSeconds()].map(n => String(n).padStart(2, '0')).join(':')
}

const short = (text: string, n: number): string => (text.length > n ? text.slice(0, n - 1) + '…' : text)

const ctx = { folder: '', live: '', openedFor: '', session: 0 }
const alive = new Map<number, { at: number; ok: boolean }>()

async function isAlive($: any, pid: unknown): Promise<boolean> {
    const n = Number(pid)
    if (!Number.isInteger(n) || n <= 0) return false
    const seen = alive.get(n)
    if (seen && Date.now() - seen.at < 5000) return seen.ok
    let ok = false
    try {
      ok = (await $.process.run(['kill', '-0', String(n)])).exitCode === 0
    } catch {
      ok = false
    }
    alive.set(n, { at: Date.now(), ok })
    return ok
}

async function events($: any, key: string): Promise<LiveEvent[]> {
    const path = `${ctx.live}/${key}.jsonl`
    try {
      const { size } = await $.fs.stat(path)
      const offset = Math.max(0, size - TAIL_BYTES)
      const text: string = await $.fs.read(path, { offset, length: size - offset })
      const lines = text.split('\n')
      if (offset > 0) lines.shift()
      const out: LiveEvent[] = []
      for (const line of lines) {
        if (!line.trim()) continue
        try {
          const e = JSON.parse(line)
          out.push({ at: Number(e.at) || 0, kind: String(e.kind || ''), role: e.role ?? null, text: String(e.text || '') })
        } catch {
          // a line being written
        }
      }
      return out
    } catch {
      return []
    }
}

async function poll($: any): Promise<void> {
    let best: any = null
    try {
      const entries = await $.fs.list(ctx.live)
      for (const entry of entries) {
        if (entry.kind !== 'file' || !entry.name.endsWith('.json')) continue
        let status: any
        try {
          status = JSON.parse(await $.fs.read(`${ctx.live}/${entry.name}`))
        } catch {
          continue
        }
        if (!status) continue
        // A run started from an agent session (`owner`, its pid) shows only in that session, wherever it
        // runs: several tabs of one checkout (the autopilot's) each keep their own run. A run with no owner
        // shows in the sessions of its folder.
        const owner = Number.isInteger(status.owner) ? Number(status.owner) : 0
        const mine = owner !== 0 && owner === ctx.session
        if (owner !== 0 && !mine) continue
        if (!mine && !(belongs(ctx.folder, status.target) || belongs(ctx.folder, status.main))) continue
        status.mine = mine
        if (!best || (mine && !best.mine) || (mine === best.mine && Number(status.at) > Number(best.at))) best = status
      }
    } catch {
      best = null
    }
    let run: LiveRun | null = null
    if (best) {
      let state = String(best.state || 'running')
      let ended = String(best.ended || '')
      if (state !== 'ended' && !(await isAlive($, best.pid))) {
        state = 'ended'
        ended = ended || 'stopped'
      }
      const recent = Date.now() - Number(best.at) * 1000 < ENDED_SHOWN_MS
      if (state !== 'ended' || recent) {
        run = {
          key: String(best.key || ''),
          ticket: String(best.ticket || best.key || 'run'),
          state,
          stage: String(best.stage || 'starting'),
          stageAt: Number(best.stage_at) || 0,
          action: String(best.action || ''),
          ended,
          at: Number(best.at) || 0,
          events: await events($, String(best.key || '')),
        }
      }
    }
    await update($, runAtom, () => run)
    const tick = await update($, tickAtom, n => n + 1)
    $.ui.status(run ? statusText(run, tick) : undefined)
    if (run && run.state !== 'ended' && ctx.openedFor !== run.key) {
      ctx.openedFor = run.key
      void $.ui.open({ id: PANE, title: `Workflow ${run.ticket}` })
    }
}

function statusText(run: LiveRun, tick: number): string {
    if (run.state === 'ended') return `✓ ${run.ticket} ${run.ended || 'ended'}`
    if (run.state === 'question') return `? ${run.ticket} ${run.stage} · waiting for your answer`
    const parts = [`${FRAMES[tick % FRAMES.length]} ${run.ticket} ${run.stage}`]
    if (run.action) parts.push(short(run.action, 60))
    if (run.stageAt) parts.push(elapsed(Date.now() - run.stageAt * 1000))
    return parts.join(' · ')
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    ctx.folder = e.cwd
    ctx.live = `${(await $.env.get('HOME')) ?? ''}/.cache/android-workflow/live`
    try {
      ctx.session = Number((await $.process.hookEnv()).CLAUDE_PID) || 0
    } catch {
      ctx.session = 0
    }
    await $.command.register({ name: 'aw-live', description: 'Show the live android-workflow run of this session' })
    $.clock.every(1000, () => {
      void poll($)
    })
    void poll($)
    return next(e)
  })

  on('command.run', { command: 'aw-live' }, async $ => {
    const run = await read($, runAtom)
    await $.ui.open({ id: PANE, title: run ? `Workflow ${run.ticket}` : 'Workflow' })
    return { text: run ? `Live view of ${run.ticket} opened.` : 'No android-workflow run in this session yet; the pane fills when one starts.' }
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const run = await read($, runAtom)
    const tick = await read($, tickAtom)
    if (!run) return <Text dimColor>No android-workflow run in this session.</Text>
    const room = Math.max(3, (e.viewport?.rows ?? 24) - 5)
    const started: Record<string, number> = {}
    const history: string[] = []
    for (const ev of run.events) {
      const role = ev.role || ''
      if (ev.kind === 'action') continue
      if (ev.kind === 'start') started[role] = ev.at
      let took = ''
      if (ev.kind === 'end' && started[role]) took = ` (${elapsed((ev.at - started[role]) * 1000)})`
      const glyph = GLYPH[ev.kind] ?? ' '
      const who = ev.kind === 'start' || ev.kind === 'end' ? `${role}${took} · ` : ''
      history.push(`${clock(ev.at)} ${glyph} ${who}${short(ev.text, 160)}`)
    }
    const actions = run.events.filter(ev => ev.kind === 'action' && ev.role === run.stage).slice(-3)
    return (
      <Box flexDirection="column">
        <Text bold>{statusText(run, tick)}</Text>
        {history.slice(-room).map(line => (
          <Text dimColor={!line.includes('✓') && !line.includes('?')}>{line}</Text>
        ))}
        {run.state === 'running' && actions.map(ev => <Text dimColor>{`    · ${short(ev.text, 120)}`}</Text>)}
      </Box>
    )
  })
}
