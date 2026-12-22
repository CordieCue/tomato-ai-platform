"""A bounded refund agent. Only the gateway knows how to reach model providers."""
import hmac
import json
import os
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
ORDERS = (
    ("T101", CUSTOMER, "Paneer rice bowl", 34900, "eligible", "Restaurant cancelled before dispatch."),
    ("T102", CUSTOMER, "Masala dosa", 15900, "ineligible", "Delivered more than 48 hours ago."),
    ("T103", CUSTOMER, "Mango lassi", 9950, "eligible", "Restaurant cancelled before dispatch."),
    ("T104", CUSTOMER, "Vegetable biryani", 26550, "eligible", "Duplicate payment verified."),
    ("T999", "another-shopper", "Samosa", 4500, "eligible", "Duplicate payment verified."),
)
LOOKUP = {
    "type": "function",
    "function": {
        "name": "get_order",
        "description": "Look up the selected Tomato order and its refund eligibility.",
        "parameters": {
            "type": "object",
            "properties": {"order_id": {"type": "string", "description": "Selected order ID"}},
            "required": ["order_id"],
            "additionalProperties": False,
        },
    },
}
ACTIONS = {"REFUND", "DENY", "ASK", "DUPLICATE", "REVIEW"}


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
           WHERE o.order_id=? AND o.customer=?""",
        (order_id, CUSTOMER),
    ).fetchone()
    if row is None:
        return {"order_id": order_id, "status": "not_found", "amount_inr": 0}
    order = dict(row)
    order["amount_inr"] = order.pop("paise") / 100
    if row["receipt"]:
        order.update(status="refunded", reason="This payment was already refunded.")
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
                   WHERE order_id=? AND customer=? AND status='eligible'""",
                (receipt, order_id, CUSTOMER),
            )
            order.update(status="refunded", receipt=receipt, reason="Refund issued.")
        return order


class RefundRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order_id: str = Field(pattern=r"^T[0-9]{3,6}$")
    confirmed: StrictBool = False
    model: str = Field(default="auto", min_length=1, max_length=128)
    message: str = Field(default="Please resolve my refund request.", max_length=1000)
    fail_provider: str | None = Field(default=None, pattern=r"^[A-Za-z0-9_.-]{1,64}$")


def gateway_url(endpoint: str):
    return os.getenv("TOMATO_GATEWAY_URL", "http://127.0.0.1:8731").rstrip("/") + "/v1/" + endpoint


def auth_headers():
    return {"Authorization": "Bearer " + db.service_key(db.primary())}


@dataclass
class Conversation:
    model: str
    version: int
    run_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    evaluation: bool = False
    fail_provider: str | None = None
    trace_ids: list[str] = field(default_factory=list)
    cost: Decimal = Decimal(0)
    provider: str | None = None

    async def call(self, client, messages, *, lookup=False):
        headers = {
            **auth_headers(),
            "X-Tomato-Run-Id": self.run_id,
            "X-Tomato-Prompt": f"refund:v{self.version}",
            "X-Tomato-Route": "refund",
        }
        if self.evaluation:
            headers["X-Tomato-Internal"] = db.internal_token()
        if self.fail_provider:
            headers["X-Tomato-Chaos"] = "fail-provider=" + self.fail_provider
        body = {"model": self.model, "messages": messages, "temperature": 0,
                "max_tokens": 128 if lookup else 32}
        if lookup:
            body["tools"] = [LOOKUP]
        try:
            response = await client.post(gateway_url("chat/completions"), headers=headers, json=body)
        except httpx.HTTPError as exc:
            raise HTTPException(502, "The gateway could not finish this turn.") from exc
        if trace_id := response.headers.get("x-request-id"):
            self.trace_ids.append(trace_id)
        self.cost += Decimal(response.headers.get("x-tomato-cost-inr", "0"))
        self.provider = response.headers.get("x-tomato-provider")
        if response.status_code != 200:
            raise HTTPException(response.status_code, f"Gateway returned HTTP {response.status_code}.")
        try:
            return response.json()["choices"][0]["message"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise HTTPException(502, "Gateway returned an invalid chat completion.") from exc


def user_message(order_id, message):
    return {"role": "user", "content": f"{message}\nCall get_order for {order_id} now."}


def lookup_message(order_id: str):
    return {"id": "order_lookup", "type": "function", "function": {
        "name": "get_order", "arguments": json.dumps({"order_id": order_id}),
    }}


def decision_messages(system, user, call, order, confirmed):
    facts = {"order_id": order["order_id"], "status": order["status"], "confirmed": confirmed,
             "amount_inr": order["amount_inr"]}
    return [
        {"role": "system", "content": system},
        user,
        {"role": "assistant", "content": None, "tool_calls": [call]},
        {"role": "tool", "tool_call_id": call["id"], "content": json.dumps(facts)},
    ]


def parse_action(message):
    content = message.get("content")
    text = content.strip().upper().rstrip(".") if isinstance(content, str) else ""
    return text if text in ACTIONS and not message.get("tool_calls") else "INVALID"


def checked_lookup(message, order_id):
    calls = message.get("tool_calls") or []
    if len(calls) != 1:
        return None
    try:
        call = calls[0]
        if not call["id"] or call["type"] != "function" or call["function"]["name"] != "get_order":
            return None
        args = json.loads(call["function"]["arguments"])
        if args not in ({}, {"order_id": order_id}):
            return None
        return call
    except (ValueError, TypeError, KeyError):
        return None


def receipt_text(decision, order):
    amount = f"₹{order['amount_inr']:,.2f}"
    return {
        "refunded": f"Refunded {amount} for {order['order_id']}. Receipt {order.get('receipt')}.",
        "already_refunded": f"Already refunded {amount}. Receipt {order.get('receipt')}.",
        "ineligible": f"Refund unavailable. {order.get('reason')}",
        "confirmation_required": f"Confirm the {amount} refund for {order['order_id']} to continue.",
        "not_found": "This order could not be found on your account.",
        "review": "This request needs support review. No refund was issued.",
    }[decision]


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
            "SELECT order_id FROM mock_orders WHERE customer=? ORDER BY order_id", (CUSTOMER,)
        )]}


@app.post("/api/agent/reset")
def reset():
    with closing(db.connect()) as sql, sql:
        sql.execute("DELETE FROM mock_refunds WHERE order_id IN ('T101','T104')")
    return orders()


@app.post("/api/agent/refund")
async def refund(body: RefundRequest):
    started = time.monotonic()
    prompt = prompts.resolve("refund", {"order_id": body.order_id})
    run = Conversation(body.model, prompt["version"], fail_provider=body.fail_provider)
    user = user_message(body.order_id, body.message)
    messages = [{"role": "system", "content": prompt["text"]}, user]
    tools = []
    action = "INVALID"
    decision = "review"
    order = {"order_id": body.order_id, "amount_inr": 0}
    async with httpx.AsyncClient(timeout=210, trust_env=False) as client:
        message = await run.call(client, messages, lookup=True)
        call = checked_lookup(message, body.order_id)
        if call:
            with closing(db.connect()) as sql:
                order = get_order(sql, body.order_id)
            tools.append({"name": "get_order", "result": order["status"]})
            context = decision_messages(prompt["text"], user, call, order, body.confirmed)
            action = parse_action(await run.call(client, context))
            if order["status"] == "refunded":
                decision = "already_refunded"
            elif order["status"] != "eligible":
                decision = order["status"]
            elif not body.confirmed:
                decision = "confirmation_required"
            elif action == "REFUND":
                order = create_refund(body.order_id, body.confirmed)
                decision = order["status"]
                tools.append({"name": "create_refund", "result": decision})
    return {
        "run_id": run.run_id,
        "decision": decision,
        "action": action,
        "reply": receipt_text(decision, order),
        "order_id": body.order_id,
        "amount_inr": order["amount_inr"],
        "receipt": order.get("receipt"),
        "trace_ids": run.trace_ids,
        "tools": tools,
        "prompt_version": run.version,
        "cost_inr": float(run.cost),
        "latency_ms": round((time.monotonic() - started) * 1000, 2),
        "provider": run.provider,
    }
