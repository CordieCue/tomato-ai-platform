# Architecture

```mermaid
flowchart LR
  app[Apps and refund agent] -->|/v1| gw[Gateway]
  admin[Console, evaluator, MCP client] -->|/api, /mcp| gw
  gw --> p1[Provider 1]
  gw --> p2[Provider 2]
  gw <-->|rate limits, circuits| redis[(Redis)]
  gw <-->|keys, budgets, cache, prompts| db[(SQLite)]
  gw -.->|trace, after the reply| redis
  redis -.-> traces[Trace consumer] -.-> db
  gw -->|proxy| cp[Control plane] --> db
  evals[Eval worker] -->|/v1| gw
```

Dotted lines are asynchronous. The gateway is the only public port and forwards everything outside `/v1` to the control plane.

| Process | Code | If it stops |
| --- | --- | --- |
| Gateway | `gateway.py`, `upstream.py`, `cache.py`, `guard.py`, `limits.py`, `breaker.py` | No model traffic |
| Control plane and console | `control.py`, `reports.py`, `mcp_server.py`, `web/` | No admin access. Model traffic continues |
| Trace consumer | `tracing.py` | Traces wait in Redis |
| Eval worker | `evals.py` | Jobs wait. Another worker resumes a job after its lease expires |
| Refund agent | `agent.py` | No refunds |

## One request

1. **Authenticate** the key by its hash.
2. **Rate limit** with a sliding 60-second window in Redis.
3. **Redact** personal data in every string, including tool arguments. Nothing after this step sees the original.
4. **Check blocked topics** and render a registry prompt if one is named.
5. **Rank providers** by the route's policy or a running A/B test.
6. **Look in the cache** for the selected provider, model and experiment arm. The question signature is an indexed equality test, so a miss usually needs no embedding.
7. **Reserve budget** for the largest possible cost in one transaction, so parallel requests cannot overspend.
8. **Call the provider.** The gateway always streams from it, even for JSON callers.
9. **Settle** with the token counts the provider reports, then finish the reply.

The trace is put on a bounded in-memory queue and sent to a Redis stream in batches. If the queue fills, or Redis stays unreachable for a few seconds, traces are dropped and counted in `/metrics`. Requests never wait for them. Spend reports use the ledger, so lost traces cannot change them.

## Data model

| Table | Holds | Key |
| --- | --- | --- |
| `teams`, `keys` | Limits, routing policy, blocked topics and cache settings. Key hashes, expiry and revocation | `keys.team_id` → `teams` |
| `balances` | Tokens and money used or reserved per team and month. This is the row that budget checks lock | `(team_id, period)` |
| `ledger` | One row per provider attempt that could cost money: `pending`, `settled` or `released`, with the rates used | `request_id` → `traces.id` |
| `traces` | One row per request, with every provider attempt, latency, tokens, cost and redaction count | `id`, `run_id` |
| `cache` | Answer, embedding, question signature and expiry | `(scope, question)` |
| `prompt_versions`, `active_prompts`, `promotions` | Immutable versions, the live one and the history | `(team_id, name, version)` |
| `eval_runs`, `eval_samples`, `quality` | Jobs with leases, one graded row per cell, and the scores that routing reads | `run_id` |
| `experiments`, `shadow_results` | A/B and shadow tests and their comparisons | one live test per kind and route |
| `mock_orders`, `mock_refunds` | The refund agent's data | one refund per `order_id` |

Money is stored as integers. Redis holds only short-lived state: rate windows, circuits, provider pauses, latencies and traces in transit.

## Decisions

**Fallback stops at the first visible token.** After that, a second provider would give the caller two different answers joined together. A broken stream ends with an error event and no `[DONE]`. JSON callers have seen nothing yet, so they still fall back.

**Timeouts skip the retry.** A provider that has just timed out will probably do so again, so the request moves to the next one. Rate limits, 5xx errors and refused connections get one retry with jitter.

**Silence separates frozen from busy.** A short timeout would punish a provider that is only queueing work. Each gateway worker instead notes when a provider last sent it anything, on any request. If that was more than `silence_s` ago and another provider is available, the waiting request moves on. The last provider always gets its full `timeout_s`. Workers do not share this note, so one that is waiting on a single queued request can move on too early.

**Every wait has a limit.** `timeout_s` covers the first token and `idle_timeout_s` covers each gap after it. `TOMATO_DEADLINE_S` covers the whole search for a provider that answers, with 10 seconds kept back for each one still to try.

**An empty answer is a failure.** A `stop` with no text, tool call or refusal falls back, and its tokens are still charged. It is returned only when no other provider is left. It does not count against the circuit.

**The final error is true of every provider.** It is 429 only when all of them are rate limited, and 400 only when all of them rejected the request. Otherwise it is 503. `Retry-After` gives the soonest moment that one will be tried again.

**Unknown usage stays charged.** If a caller disconnects before the provider reports usage, the reservation stays in the ledger as `pending`. That may overstate spend, but the budget cannot be bypassed.

**The agent's model proposes and the database decides.** Ownership, eligibility, amount, confirmation and duplicates are checked in the transaction that issues the refund. Confirmation comes from the app and never from the model. If a small model skips the lookup, the app runs it. If it describes a due refund without issuing it, the app asks once more. The reply is compared with the committed state, so a false "your refund was processed" is replaced.

**Evals run the production loop.** They use the agent's own code and tools with fixed order data, so an eval never touches real orders. Grading is by rule. Attempting a refund that isn't allowed is always wrong, even though the tool would refuse it. Results feed the "best quality" policy.

**Shadow traffic runs after the reply.** It is limited to two calls at a time per worker, counts against the team's budget and stores similarity, latency and cost, but no text.

**SQLite over Postgres.** The project runs with one command, and one transaction covers the ledger row and the balance. The price is a single writer, which the load test shows is the second limit at scale. Connections are pooled because SQLite 3.51.0 and 3.51.1 can deadlock when threads open and close the same file, [fixed in 3.51.2](https://sqlite.org/news.html).

## Security

- Keys are stored as hashes and shown once. Revoking one takes effect on the next request.
- The admin token protects `/api` and `/mcp`. Evaluator hooks and chaos headers do nothing unless the flag is on.
- Evaluator keys expire after 7 days and share a ₹500 spending cap (`TOMATO_EVAL_CAP_INR`).
- Provider error bodies are never logged or returned, because they can repeat the prompt.
- Traces hold no prompts or replies, apart from an optional redacted preview of 200 characters.
