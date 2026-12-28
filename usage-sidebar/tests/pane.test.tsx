import { expect, test } from 'claude-code/testing'

const PANE = {
  plugin: 'usage-sidebar',
  component: 'Pane',
  requestId: 'usage',
  props: {
    title: 'Claude usage',
    isFocused: false,
    bodyColumns: 40,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 20 },
    view: {},
  },
} as const

const LIMITS = { source: 'claude', error: null, limits: [
  { key: 'five_hour', label: 'Session (5 hr)', percent: 42.4, resets_at: '2099-01-01T00:00:00Z' },
] }
const SUMMARY = { totals: { requests: 12, input_tokens: 1000, output_tokens: 500,
  cache_creation_input_tokens: 0, cache_read_input_tokens: 20000, cost_usd: 3.456 },
  by_model: [{ model: 'claude-opus-5-5', cost_usd: 3.456 }] }

test('shows limits and today from the monitor, on every surface', async ($, on) => {
  on('command.register', () => ({ value: { command: 'usage-pane' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('clock.now', () => ({ value: Date.parse('2026-12-17T19:00:00Z') }))
  on('clock.every', () => ({ value: { cancel: () => {} } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('http.fetch', (_, e) => ({
    value: { status: 200, ok: true, headers: {}, text: JSON.stringify(e.url.includes('/api/limits') ? LIMITS : SUMMARY) },
  }))

  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  await $.command.run({ command: 'usage-pane', args: '' })

  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    expect((await ui.find({ type: 'Text', text: /Session/ }))?.text).toBe('Session (5 hr)')
    expect((await ui.find({ type: 'Text', text: /42%/ }))?.text).toBe('42%')
    expect((await ui.find({ type: 'Text', text: /\$3\.46/ }))?.text).toContain('12 requests')
    await ui.unmount()
  }
})

test('says so when the monitor is not running', async ($, on) => {
  on('command.register', () => ({ value: { command: 'usage-pane' } }))
  on('ui.open', () => ({ value: { isPlaced: true } }))
  on('clock.now', () => ({ value: Date.parse('2026-12-17T19:00:00Z') }))
  on('clock.every', () => ({ value: { cancel: () => {} } }))
  on('http.fetch', () => { throw new Error('ECONNREFUSED') })

  await $.command.run({ command: 'usage-pane', args: '' })
  const ui = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect((await ui.find({ type: 'Text', text: /reach/ }))?.text).toContain('Is it running?')
  await ui.unmount()
})
