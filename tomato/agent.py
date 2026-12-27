"""Tomato's refund agent. A separate service whose only route to a model is the gateway.

The model chooses which tool to call. The tools decide what is allowed: ownership, eligibility, amount,
confirmation and idempotency are all rechecked in the database, so a wrong or manipulated model cannot move money.
"""
import hmac
import json
import os
import re
import time
import uuid
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from decimal import Decimal

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from . import db, prompts

CUSTOMER = "demo-shopper"
MAX_STEPS = 6
ORDERS = (
    ("T101", CUSTOMER, "Paneer rice bowl", 34900, "eligible", "Restaurant cancelled before dispatch."),
    ("T102", CUSTOMER, "Masala dosa", 15900, "ineligible", "Delivered more than 48 hours ago."),
    ("T103", CUSTOMER, "Mango lassi", 9950, "eligible", "Restaurant cancelled before dispatch."),
    ("T104", CUSTOMER, "Vegetable biryani", 26550, "eligible", "Duplicate payment verified."),
    ("T999", "another-shopper", "Samosa", 4500, "eligible", "Duplicate payment verified."),
)


def tool(name, description, **extra):
    properties = {"order_id": {"type": "string", "description": "Order ID such as T101"}, **extra}
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}}}


TOOLS = [
    tool("get_order", "Look up an order. Always call this first."),
    tool("create_refund", "Refund an order. Only when status is eligible and customer_confirmed is true."),
    tool("escalate", "Hand the case to a human when the order is not found or the case is unclear.", reason={"type": "string"}),
]


def init():
    prompts.init()
    with closing(db.connect()) as sql, sql:
        sql.executescript("""
            CREATE TABLE IF NOT EXISTS mock_orders (
                order_id TEXT PRIMARY KEY, customer TEXT NOT NULL, item TEXT NOT NULL,
                paise INTEGER NOT NULL CHECK(paise > 0), status TEXT NOT NULL, reason TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mock_refunds (
                order_id TEXT PRIMARY KEY REFERENCES mock_orders(order_id),
                receipt TEXT NOT NULL UNIQUE, paise INTEGER NOT NULL CHECK(paise > 0)
            );
        """)
        sql.executemany("INSERT OR IGNORE INTO mock_orders VALUES (?,?,?,?,?,?)", ORDERS)
        sql.execute("INSERT OR IGNORE INTO mock_refunds VALUES ('T103','RF-demo',9950)")


def get_order(sql, order_id):
    row = sql.execute(
        """SELECT o.order_id, o.item, o.paise, o.status, o.reason, r.receipt
           FROM mock_orders o LEFT JOIN mock_refunds r USING(order_id)
           WHERE o.order_id=? AND o.customer=?""", (order_id, CUSTOMER)).fetchone()
    if row is None:
        return {"order_id": order_id, "status": "not_found", "amount_inr": 0}
    order = dict(row)
    order["amount_inr"] = order.pop("paise") / 100
    if row["receipt"]:
        order.update(status="refunded", reason="This payment was already refunded.")
    else:
        del order["receipt"]
    return order


def create_refund(order_id: str, confirmed: bool):
    """One receipt per order. Recheck ownership, eligibility and amount under the write lock."""
    with closing(db.connect()) as sql, sql:
        sql.execute("BEGIN IMMEDIATE")
        order = get_order(sql, order_id)
        if order["status"] == "refunded":
            order["status"] = "already_refunded"
        elif order["status"] == "eligible" and not confirmed:
            order["status"] = "confirmation_required"
        elif order["status"] == "eligible":
            receipt = "RF-" + uuid.uuid4().hex[:16]
            sql.execute(
                """INSERT INTO mock_refunds SELECT order_id,?,paise FROM mock_orders
                   WHERE order_id=? AND customer=? AND status='eligible'""", (receipt, order_id, CUSTOMER))
            order.update(status="refunded", receipt=receipt, reason="Refund issued.")
        return order


class LiveTools:
    """Runs tool calls for one signed-in customer. `confirmed` comes from the app, never from the model."""

    def __init__(self, confirmed):
        self.confirmed, self.order, self.issued, self.escalated = confirmed, None, False, False

    def run(self, name, order_id):
        if name == "escalate":
            self.escalated = True
            return {"order_id": order_id, "status": "escalated"}
        if name == "create_refund":
            order = create_refund(order_id, self.confirmed)
            if order["status"] == "refunded":
                self.issued, self.order = True, order
        else:
            with closing(db.connect()) as sql:
                order = get_order(sql, order_id)
        if not self.issued:
            self.order = order
        return {**order, "customer_confirmed": self.confirmed}

    @property
    def refund_due(self):
        """The database says eligible, the customer confirmed, and no refund has been issued."""
        return self.confirmed and not self.issued and bool(self.order) and self.order["status"] == "eligible"

    @property
    def decision(self):
        status = self.order["status"] if self.order else None
        if self.issued:
            return "refunded"
        if status in ("refunded", "already_refunded"):
            return "already_refunded"
        if status == "eligible" and not self.confirmed:
            return "confirmation_required"
        return status if status in ("ineligible", "not_found", "confirmation_required") else "review"


def gateway_url(endpoint: str):
    return os.getenv("TOMATO_GATEWAY_URL", "http://127.0.0.1:8731").rstrip("/") + "/v1/" + endpoint


def auth_headers():
    return {"Authorization": "Bearer " + db.service_key(db.primary())}


@dataclass
class Conversation:
    """One run ID across every model call. The prompt version is pinned after the first reply."""
    model: str = "auto"
    version: int | None = None
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    evaluation: bool = False
    fail_provider: str | None = None
    trace_ids: list[str] = field(default_factory=list)
    cost: Decimal = Decimal(0)
    provider: str | None = None
    steps: list[dict] = field(default_factory=list)

    async def call(self, client, messages):
        headers = {**auth_headers(), "X-Tomato-Run-Id": self.run_id, "X-Tomato-Route": "refund"}
        if self.evaluation:
            headers["X-Tomato-Internal"] = db.internal_token()
        if self.fail_provider:
            headers["X-Tomato-Chaos"] = "fail-provider=" + self.fail_provider
        prompt = {"name": "refund", "variables": prompts.REFUND_VARIABLES}
        if self.version:
            prompt["version"] = self.version
        body = {"model": self.model, "messages": messages, "tools": TOOLS, "temperature": 0, "max_tokens": 200,
                "tomato": {"prompt": prompt}}
        try:
            response = await client.post(gateway_url("chat/completions"), headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise HTTPException(502, "The gateway could not finish this turn.") from exc
        if trace_id := response.headers.get("x-request-id"):
            self.trace_ids.append(trace_id)
        self.cost += Decimal(response.headers.get("x-tomato-cost-inr", "0"))
        if response.status_code != 200:
            raise HTTPException(response.status_code, f"Gateway returned HTTP {response.status_code}.")
        self.provider = response.headers.get("x-tomato-provider")
        if ":v" in response.headers.get("x-tomato-prompt", ""):
            self.version = int(response.headers["x-tomato-prompt"].rsplit(":v", 1)[1])
        try:
            return response.json()["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise HTTPException(502, "Gateway returned an invalid chat completion.") from exc

    async def resolve(self, client, text, tools):
        """Bounded tool loop. Returns the model's final words."""
        messages, mentioned = [{"role": "user", "content": text}], re.search(r"\bT\d{3,6}\b", text.upper())
        nudged = False
        for _ in range(MAX_STEPS):
            message = await self.call(client, messages)
            calls = message.get("tool_calls") or []
            if not calls:
                if tools.refund_due and not nudged:
                    # Small models sometimes describe the refund call instead of making it. Ask once more.
                    nudged = True
                    messages += [{"role": "assistant", "content": message.get("content") or ""},
                                 {"role": "user", "content": "Yes, I confirm. Use the create_refund tool now."}]
                    continue
                if self.steps or not mentioned:
                    return (message.get("content") or "").strip()
                # Small models sometimes answer without looking. The lookup is read-only, so the app runs it for them.
                calls = [{"id": "app-lookup", "type": "function", "function": {
                    "name": "get_order", "arguments": json.dumps({"order_id": mentioned[0]})}}]
            messages.append({"role": "assistant", "content": message.get("content"), "tool_calls": calls})
            for call in calls:
                name, result = call["function"]["name"], {"status": "error", "reason": "Unknown tool or invalid order_id."}
                order_id = None
                try:
                    order_id = str(json.loads(call["function"]["arguments"])["order_id"]).strip().upper()
                    if name in ("get_order", "create_refund", "escalate") and re.fullmatch(r"T\d{3,6}", order_id):
                        result = tools.run(name, order_id)
                except (ValueError, KeyError, TypeError):
                    pass
                self.steps.append({"name": name, "order_id": order_id, "result": result["status"],
                                   "by": "app" if call["id"] == "app-lookup" else "model"})
                messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result, ensure_ascii=False)})
        return ""


def verified_outcome(decision, order):
    """Built from committed state. This is the line a customer can rely on."""
    order = order or {}
    amount = f"₹{order.get('amount_inr', 0):,.2f}"
    return {
        "refunded": f"Refunded {amount} for {order.get('order_id')}. Receipt {order.get('receipt')}.",
        "already_refunded": f"Already refunded {amount}. Receipt {order.get('receipt')}.",
        "ineligible": f"Refund unavailable. {order.get('reason')}",
        "confirmation_required": f"Confirm the {amount} refund for {order.get('order_id')} to continue.",
        "not_found": "This order could not be found on your account.",
        "review": "This request needs support review. No refund was issued.",
    }[decision]


CLAIMS_REFUND = re.compile(
    r"refund(ed)?\b[^.]*\b(processed|issued|completed|approved|successful)|\b(have|has been|been) refunded", re.I)


class RefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    message: str = Field(default="Please refund this order.", min_length=1, max_length=1000)
    order_id: str | None = Field(default=None, pattern=r"^T[0-9]{3,6}$")
    confirmed: StrictBool = False
    model: str = Field(default="auto", min_length=1, max_length=128)
    fail_provider: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")


@asynccontextmanager
async def lifespan(app):
    init()
    yield


def internal(x_tomato_internal: str = Header(default="")):
    if not hmac.compare_digest(x_tomato_internal.encode(), db.internal_token().encode()):
        raise HTTPException(403, "Internal access required.")


app = FastAPI(title="Tomato refund agent", lifespan=lifespan, dependencies=[Depends(internal)])


@app.get("/api/agent/orders")
def orders():
    with closing(db.connect()) as sql:
        return {"orders": [get_order(sql, row[0]) for row in sql.execute(
            "SELECT order_id FROM mock_orders WHERE customer=? ORDER BY order_id", (CUSTOMER,)).fetchall()]}


@app.post("/api/agent/reset")
def reset():
    with closing(db.connect()) as sql, sql:
        sql.execute("DELETE FROM mock_refunds WHERE order_id IN ('T101','T104')")
    return orders()


@app.post("/api/agent/refund")
async def refund(body: RefundRequest):
    started = time.monotonic()
    run, tools = Conversation(body.model, fail_provider=body.fail_provider), LiveTools(body.confirmed)
    text = body.message
    if body.order_id and body.order_id not in text.upper():
        text += f" Order {body.order_id}."
    degraded = False
    async with httpx.AsyncClient(timeout=210, trust_env=False) as client:
        try:
            words = await run.resolve(client, text, tools)
        except HTTPException as exc:
            if exc.status_code != 429 and exc.status_code < 500:
                raise
            # No model is left. A refund may already be committed, so answer from the database instead of failing.
            words, degraded = "", True
            mentioned = re.search(r"\bT\d{3,6}\b", text.upper())
            if not run.steps and mentioned:
                result = tools.run("get_order", mentioned[0])
                run.steps.append({"name": "get_order", "order_id": mentioned[0], "result": result["status"], "by": "app"})
            if tools.decision == "review":
                tools.escalated = True
    decision, order = tools.decision, tools.order
    outcome = verified_outcome(decision, order)
    if not words or (decision not in ("refunded", "already_refunded") and CLAIMS_REFUND.search(words)):
        words = outcome  # never repeat a claim that the database does not support
    return {
        "run_id": run.run_id, "decision": decision, "reply": words, "outcome": outcome,
        "order_id": (order or {}).get("order_id") or body.order_id, "amount_inr": (order or {}).get("amount_inr", 0),
        "receipt": (order or {}).get("receipt"), "escalated": tools.escalated, "degraded": degraded,
        "trace_ids": run.trace_ids, "tools": run.steps,
        "prompt_version": run.version, "cost_inr": float(run.cost), "provider": run.provider,
        "latency_ms": round((time.monotonic() - started) * 1000, 2),
    }
