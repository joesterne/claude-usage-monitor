export type LimitBar = { key: string; label: string; percent: number; resetsAt: string | null }
export type Snapshot = {
  isReachable: boolean
  error: string | null
  limits: LimitBar[]
  todayCost: number
  todayRequests: number
  todayTokens: number
  topModels: { model: string; cost: number }[]
  checkedAt: number
}

declare module 'claude-code' {
  interface PluginState {
    'usage-sidebar': { snapshot: Shaped<Snapshot | null> }
  }
}
