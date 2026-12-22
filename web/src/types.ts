export type Policy = 'cheapest' | 'fastest' | 'quality'
export interface Team {
  id: string
  name: string
  rpm: number
  budget_inr: number
  token_budget: number
  spent_inr: number
  spent_tokens: number
  policy: Policy
  blocked_topics: string[]
  cache_ttl: number
  cache_threshold: number
  keys: { id: string; prefix: string; revoked: boolean }[]
  routes: Record<string, Policy>
}
export interface Overview {
  requests: number
  spend_inr: number
  p50_ms: number
  p95_ms: number
  error_rate: number
  cache_hit_rate: number
  fallbacks: number
  series: { at: string; requests: number; spend_inr: number; errors: number }[]
  teams: { id: string; name: string; requests: number; spend_inr: number }[]
  providers: { name: string; model: string; state: string; requests: number; p50_ms: number }[]
}
export interface Trace {
  id: string
  team_id: string
  team_name: string
  run_id: string
  at: string
  route: string
  provider: string
  model: string
  prompt: string
  status: number
  latency_ms: number
  ttft_ms: number | null
  input_tokens: number
  output_tokens: number
  cost_inr: number
  cache: string
  fallback: boolean
  error: string
  attempts: { provider: string; model: string; status: string | number; latency_ms: number }[]
  redactions: number
}
export interface Version {
  version: number
  template: string
  variables: string[]
  created_at: number
}
export interface Prompt {
  name: string
  active_version: number
  versions: Version[]
}
export interface EvalRun {
  id: string
  status: string
  dataset: string
  created_at: number
  completed: number
  total: number
  results: {
    version: number
    model: string
    accuracy: number
    latency_ms: number
    cost_inr: number
    samples: number
    errors: number
  }[]
  error: string | null
}
export interface Dataset {
  id: string
  name: string
  cases: { input: string; expected: string }[]
}
export interface Order {
  order_id: string
  item: string
  amount_inr: number
  status: string
  reason: string
}
export interface Resolution {
  run_id: string
  decision: string
  reply: string
  amount_inr: number
  order_id: string
  trace_ids: string[]
  tools: { name: string; result: string }[]
  prompt_version: number
  cost_inr: number
  latency_ms: number
  provider: string
}
