# Tomato AI platform

An OpenAI-compatible LLM gateway for a food delivery company, with a control plane, trace pipeline, eval runner and a refund agent that reaches models only through the gateway.

![Gateway overview](docs/console-overview.png)

**Live platform:** https://strongman-audience-sinless.ngrok-free.dev · API base `https://strongman-audience-sinless.ngrok-free.dev/v1` · console login `tomato-demo-viewer` (read-only). The host's free tier shows browsers one notice page first, so select **Visit Site**. API clients do not see it.

**For judges:** [Open the live demo](https://cordiecue.github.io/tomato-ai-platform/) and select **Run outage rehearsal**. It sends two real completions, forces the first provider to fail on the second request, and lets you download both routing and billing receipts. No admin token is needed. [Example receipts](docs/outage-rehearsal.json)

At 50 concurrent streams one gateway worker added **9.8 ms at p95 on a cache miss** and **6.6 ms with tools**. All 1,200 requests across four benchmark cases succeeded. On a busy laptop running on battery, the median rose to 31.1 ms and 16.7 ms. [Method and measurements](#load-test)

## Run it

You need Linux x86-64, Python 3.13, Node 22 and about 4 GB of disk. The default setup uses two local models, so no API keys are needed.

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt -c constraints.txt   # includes a Redis binary for Linux
(cd web && npm ci && npm run build)
python inference/local.py install    # llama.cpp, Ollama and two Qwen models, checked by SHA-256
python scripts/up.py                 # creates .env, starts every service, restarts any that crash
```

Open http://127.0.0.1:8731 and sign in with `TOMATO_ADMIN_TOKEN` from `.env`.

**Settings:** the launcher writes `.env` with random tokens. [`.env.example`](.env.example) lists every setting, and only the two tokens are required.

**Logins:** the full admin token is `TOMATO_ADMIN_TOKEN` in your own `.env`. On the hosted demo, sign in with `tomato-demo-viewer`. This public login can read every console page and run the mock refund agent, and it cannot change anything else. The [playground](https://cordiecue.github.io/tomato-ai-platform/) needs no login. To allow a viewer login on your own host, set `TOMATO_VIEWER_TOKEN`.

**Docker:** `python3 tomato/setup.py && docker compose up --build`. The first start downloads both models.

**Public address.** The fixed link finds whichever of two tunnels is healthy, Cloudflare first and localhost.run second. The live platform address above is a separate, permanent one. All of them end at one computer, so it must stay on.

**Independent failover on the public demo.** In the outage rehearsal, select **Simulate failure of both local model servers**. The gateway sends the synthetic case to Kilo's independently hosted `kilo-auto/free` endpoint. Both local servers and the gateway can keep running while the request exercises this failure path. The gateway itself must be online. [Two-way failover receipts](docs/hosted-failover.json)

To reproduce the three-provider deployment with the native launcher, set `TOMATO_PROVIDERS=providers.judges.json` in `.env` and restart. The profile keeps the local endpoints first under the default cheapest policy. You can select `model="kilo"` explicitly. Kilo's free pool can rotate models, is rate-limited, and may retain inputs. Use synthetic cases on this deployment. Its ₹20 input and ₹80 output rates per million tokens are internal demo tariffs. [Kilo free-tier policy](https://kilo.ai/docs/getting-started/using-kilo-for-free)

**Hosted providers:** any OpenAI-compatible API works. Copy `providers.example.json` to `providers.json`, replace the example prices with your provider's current ones, set the keys and `TOMATO_PROVIDERS=providers.json` in `.env`, then run `python scripts/up.py --no-models`.

**Check a running platform:**

```bash
python scripts/acceptance.py    # end-to-end checks against the running models
python -m pytest                # includes concurrency, malformed streams and cache isolation
```

## Use it

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8731/v1", api_key="tm_...")
client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "Hello"}], stream=True)
```

A configured model name goes to that model first. Any other name, such as `auto`, follows the team's routing policy. Both retain the remaining providers as fallbacks.

| Header | Direction | Meaning |
| --- | --- | --- |
| `X-Tomato-Route` | request | Names the use case, so a team can use a different policy for each route |
| `X-Tomato-Run-Id` | request | Groups the calls of one conversation or agent run |
| `X-Tomato-Chaos: fail-provider=<name>` | request | Treats that provider as failing, for this request only |
| `X-Request-Id` | response | Trace ID |
| `X-Tomato-Provider`, `-Fallback`, `-Cache`, `-Overhead-Ms` | response | What served the request |
| `X-Tomato-Attempts` | response | Every provider tried and why it was left, such as `llama=timeout, ollama=ok` |

To use a prompt from the registry, add `"tomato": {"prompt": {"name": "refund", "variables": {...}}}` to the request body.

**Evaluator hooks**, active only when `TOMATO_EVAL_ENABLED=true`:

```bash
curl -X POST localhost:8731/api/eval/team -d '{"rpm": 60, "budget_inr": 50, "blocked_topics": ["gambling"]}'
curl localhost:8731/api/eval/providers      # {"providers":["llama","ollama"]}
```

## What is built

| Area | Behaviour |
| --- | --- |
| Gateway | Streaming, tool calls, per-team keys, OpenAI error shapes |
| Routing | Cheapest, fastest or best quality, per team and per route. One retry with backoff, fallback on 429, 5xx, timeouts, frozen providers, empty or malformed answers and broken connections, shared circuit breaker |
| Budgets | Monthly ₹ and token budgets, RPM per key. Cost uses the token counts the provider reports |
| Cache | Semantic, isolated by team, user context, route, selected model and A/B arm, with a configurable threshold and TTL |
| Guardrails | Redacts phone, email, Aadhaar, PAN and card numbers before the cache, the provider and the logs. Blocked topics. JSON Schema output with one repair attempt |
| Prompts and evals | Versioned templates, two versions × two models on accuracy, latency and cost, promotion without a deploy |
| Tracing | One trace per request with every provider attempt. Dashboard with p50, p95, errors and spend by team |
| Agent | Looks up, refunds or escalates mock orders with tools |
| Extras | Admin console, load test, shadow traffic, A/B routing, MCP server, Hindi and Hinglish PII including spoken digits, judge outage rehearsal with downloadable receipts |

### Feature status

| Status | Features |
| --- | --- |
| Working and tested | Everything in the table above |
| Partly done | Blocked topics can miss indirect wording. Name redaction covers only introductions. The Docker Compose stack is built and started in CI, but not with its model containers |
| Not built | Image inputs, embeddings and other OpenAI endpoints, more than one host, user accounts and roles |

### AI usage

AI coding assistants wrote much of the code, tests and documentation in this repository, working from the author's instructions. The models inside the product are Qwen3 1.7B, Qwen2.5 1.5B and Kilo's free pool. A MiniLM encoder does the semantic matching. No model grades the evals or approves a refund.

**MCP:** connect a client to `http://127.0.0.1:8731/mcp` with the admin token as the bearer token, or run `python -m tomato.mcp_server` for stdio. Then ask "which team spent the most yesterday?".

## Outage drills

These were run on the live stack against the real model servers, without the chaos header.

| What was done to the first provider | What callers saw |
| --- | --- |
| Frozen with `SIGSTOP`, so it accepts connections and never answers | Three requests moved to the second provider after 10 s of silence (11 to 14 s in total). Then the circuit opened and the next request took 0.5 s |
| Thawed | The first request after the cooldown was the probe. It succeeded and the circuit closed |
| Killed with `SIGKILL` | Requests were served by the second provider in 0.9 s. The launcher restarted the server in about 6 s |
| 50 streams at once on the laptop's CPU models | All 50 finished. 16 moved to the second provider. Median first token was 34 s, because the models were the limit |

`tests/test_fallback.py` covers these cases and others with scripted providers. Most of it failed on the previous release.

## Load test

The verification run used `python scripts/loadtest.py --workers 1 --streams 50 --requests 300`. Each case ran 300 requests with 50 concurrent streams. The scripted upstream waits 200 ms before streaming 40 tokens. The client, upstream and gateway shared one 12-core machine. Added p95 is the difference between the gateway and direct first-token p95s. The per-request gateway timer separately reported 11.0 ms p95 on misses and 5.4 ms with tools.

| 50 streams, 1 worker | First token p50 | p95 | Added at p95 | Failures |
| --- | ---: | ---: | ---: | ---: |
| Direct to provider | 202.5 ms | 208.2 ms | — | 0/300 |
| Cache lookup and miss | 208.6 ms | 218.0 ms | 9.8 ms | 0/300 |
| Tool request | 206.7 ms | 214.8 ms | 6.6 ms | 0/300 |
| Cache hit | 12.0 ms | 13.1 ms | — | 0/300 |

The table comes from the previous release on a quiet machine. The current release was then run five times on the same laptop on battery, short of memory and with a browser and the live models running. Added p95 had a median of 31.1 ms on a miss (23.1 to 70.4) and 16.7 ms with tools (11.3 to 27.6), so one run passed 50 ms. In alternating runs, the previous and current releases varied by the same amount.

The load test also found three bugs that the unit tests had missed: a deadlock in SQLite 3.51.1 when many threads open and close a file, a crash when several workers start on a new database, and a cache lookup that added 467 ms at p95. All three are fixed.

**At 10x** (500 streams, about 440 requests/s offered), nothing failed but requests queued:

| 500 streams | 1 worker | 4 workers | 8 workers |
| --- | --- | --- | --- |
| Requests per second, with tools | 151 | 288 | 342 |
| Added at p95, with tools | 2,037 ms | 922 ms | 639 ms |
| Cache hit p95 | 2,248 ms | 22 ms | 22 ms |

## Eval results

Six refund cases × two versions × two models produced 24 completed evaluations. Each cell runs the agent's real tool loop against fixed order data. [Download the run summary](docs/refund-eval.json)

| Prompt | Model | Accuracy | Time per case | Cost of the run |
| --- | --- | --- | --- | --- |
| v1 | qwen3-1.7b | 6/6 | 4.59 s | ₹0.0941 |
| v1 | qwen2.5:1.5b | 4/6 | 3.63 s | ₹0.1017 |
| v2 | qwen3-1.7b | 6/6 | 4.44 s | ₹0.1117 |
| v2 | qwen2.5:1.5b | 5/6 | 3.26 s | ₹0.1411 |

On v1, both of the smaller model's mistakes were attempts to refund orders it should not have. On v2 its one mistake was an incomplete answer. In a second set of four pressure and injection cases it still attempted a refund it should have refused, on both versions. This is why the refund tool checks every rule itself. With so few cases, treat the numbers as a demonstration and not as a benchmark.

The separate `refund-holdout-v1` dataset adds ten cases covering expired or unverified claims, cancelled confirmation, another shopper’s order, an uncertain order ID, an unsettled bank credit after a refund, and eligible refunds including fractional rupee amounts. Select **Refund holdout** and choose two models in the eval dashboard. A wrong-order or repeated refund attempt fails grading. The two local models completed all 40 evaluations. Qwen2.5 scored 6/10 on v1 and 10/10 on v2. Qwen3 scored 10/10 on each. In a separate v2 smoke test, Kilo correctly issued a confirmed refund, requested missing confirmation and referred an inaccessible order for review. [Holdout run](docs/refund-holdout-eval.json) · [Hosted smoke test](docs/hosted-refund-eval.json)

## Competition checks

| Scoring area | What to inspect or repeat |
| --- | --- |
| Gateway · 15 | `tests/test_upstream_edges.py` checks interleaved tool calls and a premature SSE terminator. `tests/test_gateway.py` exercises SDK streaming, JSON and malformed requests. |
| Routing · 15 | Gateway tests cover retry, fallback, five failures opening a breaker, a single half-open probe, a probe that disconnects mid-answer and both providers down. `tests/test_fallback.py` adds frozen, stalled, empty and malformed answers, `Retry-After`, the overall deadline and recovery when every circuit is open. The live rehearsal exposes the sequence of attempted providers. |
| Budgets · 10 | `tests/test_limits.py` races two keys for the last reservation. The gateway tests cover exact RPM and disconnects. A request with missing or malformed usage retains its hold until reconciled. |
| Cache · 8 | `tests/test_cache.py` checks units, negation, alternatives, user context, provider selection and A/B arms. Gateway tests check actual hits, team isolation and expiry. |
| Guardrails · 12 | `tests/test_guard.py` covers Indian identifiers and Hindi speech. Gateway tests inspect the payload sent on both the initial call and the JSON repair attempt. |
| Prompts and evals · 12 | `tests/test_agent.py` checks promotion, version pinning and the complete eval matrix. The table above reports the models’ decisions on real tool loops. |
| Observability · 10 | Gateway tests stop trace delivery and check that inference continues. Control tests reconcile the dashboard with the ledger. Receipts expose trace and settlement values for one team's request. |
| Reference agent · 8 | `scripts/acceptance.py` runs the live refund agent under a provider outage, then checks duplicate handling, ineligibility, confirmation and trace visibility. If every model is down, the agent answers from order records or hands over to a person, and it never loses a refund that was already issued. The script resets seeded orders, so run it on a disposable demo database. |
| Engineering · 10 | The load test above isolates gateway overhead. CI runs the suite, builds the container and checks the gateway, evaluator hooks and console. |
| Bonus · up to 30 | The outage rehearsal checks a real failover, redaction and ledger reconciliation together. The platform also ships MCP spend queries, A/B assignment, shadow comparisons and Hindi PII redaction. |

A rehearsal receipt contains provider attempts, redaction count, status, latency, tokens, spend and pending holds. It can be read through `GET /api/eval/receipts/{request_id}` using the issuing team's bearer key when evaluation hooks are enabled. The UI fetches it after the async trace has landed.

## Four design questions

**Where does the hot path end?** When the last byte is sent and the spend is settled. Tracing, shadow calls, cache writes, dashboards and evals run after or beside it. If the trace queue, the control plane or Redis is down, model requests still succeed.

**How does the circuit breaker open and close?** Five failures within 30 seconds open it, and every gateway worker sees that through Redis. After 15 seconds one request is let through as a probe. If it succeeds the circuit closes. If it fails the circuit reopens for twice as long, up to 2 minutes. A timeout counts as two failures, because timeouts arrive too slowly to reach five. If every other provider has failed, one request at a time may probe an open circuit early, so the platform recovers as soon as any provider does. A 429 with `Retry-After` pauses that provider for the stated time, up to a minute. Chaos headers never affect any of this.

**How does the cache avoid a wrong answer?** Similarity alone is not safe. "Delhi to Mumbai" and "Mumbai to Delhi" score 0.99, and "is pork halal" against "is pork not halal" scores 0.98. So a stored answer is used only when two checks agree: the question's key terms, numbers, negation, direction and type of answer are identical, and the embeddings pass the team's threshold. Requests with personal data, tools, history, non-zero temperature or time-dependent words skip the cache. The cost is a lower hit rate.

**What breaks first at 10x traffic?** The gateway's Python process, at about 150 requests/s per worker. Adding workers moves the limit to SQLite, which allows one writer at a time while each request reserves and settles budget. Cache hits, which skip the ledger, stay at 22 ms. The next step is to hold budget balances in Redis or Postgres.

[Architecture and trade-offs](ARCHITECTURE.md)

## Limits

- Both default providers run on one machine, so they can fail together. Their ₹ prices are internal charges, not vendor prices.
- State is SQLite and Redis on a single host. More hosts need Postgres.
- Redaction uses patterns. It recognises names only in phrases like "मेरा नाम … है", and it does not read images.
- Topic blocking combines word lists and similarity, so it can miss an indirect phrasing or block a harmless one.
- When the smaller model covers for the larger one, a few refunds go to human review instead of finishing: 2 of 30 in a live test. No wrong refund was issued.
- Run the public port behind TLS, and turn off `TOMATO_EVAL_ENABLED` in production.
