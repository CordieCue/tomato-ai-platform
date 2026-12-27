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
  p50_ms: number | null
  p95_ms: number | null
  ttft_p50_ms: number | null
  overhead_p95_ms: number | null
  error_rate: number
  rejected: number
  cache_hit_rate: number | null
  cache_hits: number
  cache_lookups: number
  fallbacks: number
  redactions: number
  series: { at: string; requests: number; spend_inr: number; errors: number }[]
  teams: { id: string; name: string; requests: number; spend_inr: number }[]
  providers: { name: string; model: string; state: string; requests: number; p50_ms: number | null }[]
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
  overhead_ms: number | null
  similarity: number | null
  variant: string | null
  preview: string | null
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
  tools: { name: string; order_id: string | null; result: string; by: string }[]
  outcome: string
  receipt: string | null
  escalated: boolean
  degraded: boolean
  prompt_version: number
  cost_inr: number
  latency_ms: number
  provider: string
}
export interface Arm {
  requests: number
  p50_ms: number | null
  p95_ms: number | null
  error_rate: number
  cost_per_request_inr: number | null
}
export interface ShadowReport {
  samples: number
  errors: number
  mean_similarity: number | null
  same_action_rate: number | null
  primary_p50_ms: number | null
  candidate_p50_ms: number | null
  primary_inr: number
  candidate_inr: number
}
export interface Experiment {
  id: string
  kind: 'ab' | 'shadow'
  route: string
  control: string
  candidate: string
  percent: number
  active: boolean
  created: number
  report: { A: Arm; B: Arm } | ShadowReport
}
