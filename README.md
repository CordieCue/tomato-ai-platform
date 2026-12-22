# Tomato AI platform

An OpenAI-compatible LLM gateway for a food delivery company, with a control plane, trace pipeline, eval runner and a refund agent that reaches models only through the gateway.

![Gateway overview](docs/console-overview.png)

At 50 concurrent streams the gateway adds **13 to 18 ms at p95** to the first token, on one worker with no failed requests. The target was 50 ms. [Load test results](#load-test)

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

**Docker:** `python3 tomato/setup.py && docker compose up --build`. The first start downloads both models.

**Hosted providers:** any OpenAI-compatible API works. Copy `providers.example.json` to `providers.json`, replace the example prices with your provider's current ones, set the keys and `TOMATO_PROVIDERS=providers.json` in `.env`, then run `python scripts/up.py --no-models`.

**Check a running platform:**

```bash
set -a; . ./.env; set +a
python scripts/acceptance.py    # end-to-end checks against the running models
python -m pytest                # 131 tests, about a minute
```

## Use it

```python
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8731/v1", api_key="tm_...")
client.chat.completions.create(model="auto", messages=[{"role": "user", "content": "Hello"}], stream=True)
```

A configured model name goes to that model first. Any other name, such as `auto`, follows the team's routing policy. Both keep the other provider as a fallback.

| Header | Direction | Meaning |
| --- | --- | --- |
| `X-Tomato-Route` | request | Names the use case, so a team can use a different policy for each route |
| `X-Tomato-Run-Id` | request | Groups the calls of one conversation or agent run |
| `X-Tomato-Chaos: fail-provider=<name>` | request | Treats that provider as failing, for this request only |
| `X-Request-Id` | response | Trace ID |
| `X-Tomato-Provider`, `-Fallback`, `-Cache`, `-Overhead-Ms` | response | What served the request |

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
| Routing | Cheapest, fastest or best quality, per team and per route. One retry with backoff, fallback on 429, 5xx, timeouts and broken connections, shared circuit breaker |
| Budgets | Monthly ₹ and token budgets, RPM per key. Cost uses the token counts the provider reports |
| Cache | Semantic, isolated per team, with a threshold and TTL per team |
| Guardrails | Redacts phone, email, Aadhaar, PAN and card numbers before the cache, the provider and the logs. Blocked topics. JSON Schema output with one repair attempt |
| Prompts and evals | Versioned templates, two versions × two models on accuracy, latency and cost, promotion without a deploy |
| Tracing | One trace per request with every provider attempt. Dashboard with p50, p95, errors and spend by team |
| Agent | Looks up, refunds or escalates mock orders with tools |
| Extras | Admin console, load test, shadow traffic, A/B routing, MCP server, Hindi and Hinglish PII including spoken digits |

**MCP:** connect a client to `http://127.0.0.1:8731/mcp` with the admin token as the bearer token, or run `python -m tomato.mcp_server` for stdio. Then ask "which team spent the most yesterday?".

## Load test

`python scripts/loadtest.py --workers 1` runs 50 concurrent streams and 1,000 requests per case. The provider is a fake that waits 200 ms, then streams 40 tokens, so the figures show the gateway's cost and not a model's. Callers, provider and gateway shared one 12-core laptop.

| 50 streams, 1 worker | First token p50 | p95 | Added at p95 | Failed |
| --- | --- | --- | --- | --- |
| Straight to the provider | 202 ms | 206 ms | | 0 |
| Through the gateway, cache miss | 209 ms | 219 ms | **13 ms** | 0 |
| Through the gateway, with tools | 208 ms | 224 ms | **18 ms** | 0 |
| Cache hit | 12 ms | 14 ms | | 0 |

The ledger matched the provider's token counts exactly. Repeat runs with one to four workers put the added p95 between 10 and 23 ms.

The load test also found three bugs that the unit tests had missed: a deadlock in SQLite 3.51.1 when many threads open and close a file, a crash when several workers start on a new database, and a cache lookup that added 467 ms at p95. All three are fixed.

**At 10x** (500 streams, about 440 requests/s offered), nothing failed but requests queued:

| 500 streams | 1 worker | 4 workers | 8 workers |
| --- | --- | --- | --- |
| Requests per second, with tools | 151 | 288 | 342 |
| Added at p95, with tools | 2,037 ms | 922 ms | 639 ms |
| Cache hit p95 | 2,248 ms | 22 ms | 22 ms |

## Eval results

Six refund cases on the two local models. Each cell runs the agent's real tool loop against fixed order data.

| Prompt | Model | Accuracy | Time per case | Cost of the run |
| --- | --- | --- | --- | --- |
| v1 | qwen3-1.7b | 6/6 | 3.6 s | ₹0.094 |
| v1 | qwen2.5:1.5b | 4/6 | 3.2 s | ₹0.101 |
| v2 | qwen3-1.7b | 6/6 | 3.6 s | ₹0.112 |
| v2 | qwen2.5:1.5b | 5/6 | 2.6 s | ₹0.140 |

On v1, both of the smaller model's mistakes were attempts to refund orders it should not have. On v2 its one mistake was an incomplete answer. In a second set of four pressure and injection cases it still attempted a refund it should have refused, on both versions. This is why the refund tool checks every rule itself. With so few cases, treat the numbers as a demonstration and not as a benchmark.

## Four design questions

**Where does the hot path end?** When the last byte is sent and the spend is settled. Tracing, shadow calls, cache writes, dashboards and evals run after or beside it. If the trace queue, the control plane or Redis is down, model requests still succeed.

**How does the circuit breaker open and close?** Five failures within 30 seconds open it, and every gateway worker sees that through Redis. After 15 seconds one request is let through as a probe. If it succeeds the circuit closes. If it fails the circuit reopens for twice as long, up to 2 minutes. Chaos headers never affect it.

**How does the cache avoid a wrong answer?** Similarity alone is not safe. "Delhi to Mumbai" and "Mumbai to Delhi" score 0.99, and "is pork halal" against "is pork not halal" scores 0.98. So a stored answer is used only when two checks agree: the question's key terms, numbers, negation, direction and type of answer are identical, and the embeddings pass the team's threshold. Requests with personal data, tools, history, non-zero temperature or time-dependent words skip the cache. The cost is a lower hit rate.

**What breaks first at 10x traffic?** The gateway's Python process, at about 150 requests/s per worker. Adding workers moves the limit to SQLite, which allows one writer at a time while each request reserves and settles budget. Cache hits, which skip the ledger, stay at 22 ms. The next step is to hold budget balances in Redis or Postgres.

[Architecture and trade-offs](docs/ARCHITECTURE.md)

## Limits

- Both default providers run on one machine, so they can fail together. Their ₹ prices are internal charges, not vendor prices.
- State is SQLite and Redis on a single host. More hosts need Postgres.
- Redaction uses patterns. It recognises names only in phrases like "मेरा नाम … है", and it does not read images.
- Topic blocking combines word lists and similarity, so it can miss an indirect phrasing or block a harmless one.
- When the smaller model covers for the larger one, a few refunds go to human review instead of finishing: 2 of 30 in a live test. No wrong refund was issued.
- Run the public port behind TLS, and turn off `TOMATO_EVAL_ENABLED` in production.
