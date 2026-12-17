import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register } from 'claude-code'

import type { LimitBar, Snapshot } from '../types'

const PANE = 'usage'
const TITLE = 'Claude usage'
const POLL_MS = 60_000
const snapshot = atom({ plugin: 'usage-sidebar', key: 'snapshot' } as const, null, {
  shape: 'snapshot-1',
})

type Json = Record<string, unknown>
const num = (v: unknown) => (typeof v === 'number' && isFinite(v) ? v : 0)
const obj = (v: unknown): Json => (v && typeof v === 'object' ? (v as Json) : {})

async function getJson($: EngineInterface, url: string): Promise<Json> {
  const res = await $.http.fetch(url, { timeoutMs: 8000 })
  if (!res.ok) throw new Error(`HTTP ${res.status}`)
  return obj(JSON.parse(res.text))
}

function startOfToday(now: number): string {
  const d = new Date(now)
  d.setHours(0, 0, 0, 0)
  return d.toISOString()
}

async function poll($: EngineInterface, base: string, force = false): Promise<void> {
  const now = await $.clock.now()
  let next: Snapshot
  try {
    const [lim, sum] = await Promise.all([
      getJson($, `${base}/api/limits${force ? '?force=1' : ''}`),
      getJson($, `${base}/api/summary?since=${encodeURIComponent(startOfToday(now))}`),
    ])
    const bars: LimitBar[] = (Array.isArray(lim.limits) ? lim.limits : []).map(raw => {
      const b = obj(raw)
      return {
        key: String(b.key ?? b.label ?? ''),
        label: String(b.label ?? b.key ?? 'Limit'),
        percent: num(b.percent),
        resetsAt: typeof b.resets_at === 'string' ? b.resets_at : null,
      }
    })
    const totals = obj(sum.totals)
    const models = (Array.isArray(sum.by_model) ? sum.by_model : []).map(raw => {
      const m = obj(raw)
      return { model: String(m.model ?? 'unknown'), cost: num(m.cost_usd) }
    })
    next = {
      isReachable: true,
      error: typeof lim.error === 'string' ? lim.error : null,
      limits: bars,
      todayCost: num(totals.cost_usd),
      todayRequests: num(totals.requests),
      todayTokens:
        num(totals.input_tokens) +
        num(totals.output_tokens) +
        num(totals.cache_creation_input_tokens) +
        num(totals.cache_read_input_tokens),
      topModels: models.filter(m => m.cost > 0).slice(0, 3),
      checkedAt: now,
    }
  } catch (err) {
    const prev = await read($, snapshot)
    next = {
      ...(prev ?? { limits: [], todayCost: 0, todayRequests: 0, todayTokens: 0, topModels: [] }),
      isReachable: false,
      error: `Can't reach the usage monitor at ${base}. Is it running?`,
      checkedAt: now,
    }
  }
  await update($, snapshot, () => next)
}

const money = (v: number) => `$${v.toFixed(v >= 100 ? 0 : 2)}`
const compact = (v: number) =>
  v >= 1e6 ? `${(v / 1e6).toFixed(1)}M` : v >= 1e3 ? `${(v / 1e3).toFixed(1)}k` : String(Math.round(v))

function resetText(iso: string | null, now: number): string {
  if (!iso) return ''
  const ms = Date.parse(iso) - now
  if (!isFinite(ms) || ms <= 0) return 'resets soon'
  const mins = Math.round(ms / 60_000)
  if (mins < 60) return `resets in ${mins}m`
  const hrs = Math.floor(mins / 60)
  if (hrs < 48) return `resets in ${hrs}h ${mins % 60}m`
  return `resets in ${Math.round(hrs / 24)}d`
}

const levelColor = (p: number) => (p >= 90 ? 'error' : p >= 70 ? 'warning' : 'success')

export const register: Register = (on, options) => {
  const raw = typeof options.monitorUrl === 'string' && options.monitorUrl.trim()
  const base = (raw || 'http://127.0.0.1:8765').replace(/\/+$/, '')

  on('session.start', async ($, e, next) => {
    await $.command.register({ name: 'usage-pane', description: 'Show the Claude usage pane' })
    void $.ui.open({ id: PANE, title: TITLE })
    void poll($, base)
    $.clock.every(POLL_MS, () => void poll($, base))
    return next(e)
  })

  on('command.run', { command: 'usage-pane' }, async $ => {
    await $.ui.open({ id: PANE, title: TITLE })
    await poll($, base, true)
    return { text: 'Usage pane opened.' }
  })

  // A finished turn is when new usage lands, so refresh then too.
  on('turn.complete', async ($, e, next) => {
    void poll($, base)
    return next(e)
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text, Button } = $.ui.resolve(e)
    const snap = await read($, snapshot)
    const now = await $.clock.now()
    const isTerminal = e.surface === 'terminal'
    const track = isTerminal ? 'userMessageBackground' : 'promptBorder'
    const barHeight = isTerminal ? 1 : 0.3

    const refresh = (
      <Button key="refresh" label="Refresh" onPress={async () => { await poll($, base, true) }} />
    )

    if (!snap) {
      return (
        <Box flexDirection="column" gap={1}>
          <Text dimColor>Checking the usage monitor…</Text>
          {refresh}
        </Box>
      )
    }

    return (
      <Box flexDirection="column" gap={1}>
        {snap.error && <Text color={snap.isReachable ? 'warning' : 'error'}>{snap.error}</Text>}

        {snap.limits.map(bar => (
          <Box key={bar.key} flexDirection="column">
            <Box flexDirection="row" justifyContent="space-between">
              <Text bold>{bar.label}</Text>
              <Text>{Math.round(bar.percent)}%</Text>
            </Box>
            <Box backgroundColor={track} height={barHeight} width="100%">
              <Box
                backgroundColor={levelColor(bar.percent)}
                height={barHeight}
                width={`${Math.max(0, Math.min(100, Math.round(bar.percent)))}%`}
              />
            </Box>
            <Text dimColor>{resetText(bar.resetsAt, now)}</Text>
          </Box>
        ))}

        <Box flexDirection="column">
          <Text bold>Today</Text>
          <Text>
            {money(snap.todayCost)} · {compact(snap.todayTokens)} tokens · {snap.todayRequests} requests
          </Text>
          {snap.topModels.map(m => (
            <Text key={m.model} dimColor>
              {m.model}: {money(m.cost)}
            </Text>
          ))}
        </Box>

        <Box flexDirection="row" justifyContent="space-between" alignItems="center">
          <Text dimColor>
            Updated {new Date(snap.checkedAt).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}
          </Text>
          {refresh}
        </Box>
      </Box>
    )
  })
}
