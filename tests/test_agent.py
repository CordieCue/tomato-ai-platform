"""Refund safety, immutable prompt promotion and worker replay."""
import asyncio
import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tomato import agent, db, evals, prompts


class RefundTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "orders.db"

        def connect():
            sql = sqlite3.connect(path)
            sql.row_factory = sqlite3.Row
            return sql

        for p in (
            patch.object(db, "connect", connect),
            patch.object(db, "primary", return_value="support"),
            patch.object(db, "service_key", return_value="test-bearer"),
            patch.dict(os.environ, TOMATO_INTERNAL_TOKEN="secret-test-token-value-for-local"),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.admin = FastAPI()
        self.admin.include_router(prompts.router)
        self.admin.include_router(evals.router)
        agent.init()

    def test_refund_is_scoped_confirmed_and_idempotent(self):
        self.assertEqual(agent.create_refund("T101", False)["status"], "confirmation_required")
        self.assertEqual(agent.create_refund("T102", True)["status"], "ineligible")
        self.assertEqual(agent.create_refund("T999", True)["status"], "not_found")
        self.assertEqual(agent.create_refund("T103", True)["status"], "already_refunded")
        with ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(lambda _: agent.create_refund("T101", True), range(12)))
        self.assertEqual(sum(r["status"] == "refunded" for r in rows), 1)
        self.assertEqual(len({r["receipt"] for r in rows}), 1)
        self.assertEqual(len({r["amount_inr"] for r in rows}), 1)

    def test_versions_stay_pinned_across_promotion(self):
        with TestClient(self.admin) as admin:
            base = "/api/prompts/refund"
            original = admin.get("/api/prompts").json()["prompts"][0]
            result = admin.post(base + "/versions", json={"template": "Check {{order_id}}."})
            self.assertEqual(result.json()["version"], 3)
            self.assertEqual(admin.post(base + "/promote", json={"version": 3}).status_code, 200)
            body = {"variables": {"order_id": "T101"}}
            current = admin.post(base + "/render", json=body).json()
            self.assertEqual(current["text"], "Check T101.")
            pinned = admin.post(base + "/render", json={**body, "version": 1}).json()
            self.assertEqual(pinned["text"], original["versions"][0]["template"].replace("{{order_id}}", "T101"))
            self.assertEqual(admin.post(base + "/render", json={}).status_code, 422)
            self.assertEqual(admin.post(base + "/promote", json={"version": 999}).status_code, 404)
            self.assertEqual(admin.post(base + "/versions", json={"template": "{{a.b}}"}).status_code, 422)

    def test_agent_requires_internal_auth_and_calls_gateway(self):
        calls = []

        async def fake(client, url, **kwargs):
            calls.append(kwargs)
            self.assertTrue(str(url).endswith("/v1/chat/completions"))
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer test-bearer")
            if len(calls) == 1:
                message = {"role": "assistant", "tool_calls": [{
                    "id": "call_1", "type": "function",
                    "function": {"name": "get_order", "arguments": "{}"},
                }]}
            else:
                self.assertEqual(kwargs["json"]["messages"][-1]["tool_call_id"], "call_1")
                message = {"role": "assistant", "content": "REFUND"}
            return httpx.Response(200, json={"choices": [{"message": message}]},
                                  headers={"x-request-id": str(len(calls)), "x-tomato-cost-inr": "0.018"})

        with TestClient(agent.app) as app, patch.object(httpx.AsyncClient, "post", fake):
            path = "/api/agent/refund"
            body = {"order_id": "T101", "confirmed": True, "fail_provider": "one"}
            self.assertIn(app.post(path, json=body).status_code, (401, 403))
            data = app.post(path, json=body, headers={"X-Tomato-Internal": os.environ["TOMATO_INTERNAL_TOKEN"]}).json()
            self.assertEqual(data["decision"], "refunded")
            self.assertEqual(data["trace_ids"], ["1", "2"])
            self.assertAlmostEqual(data["cost_inr"], 0.036)
            self.assertEqual([t["name"] for t in data["tools"]], ["get_order", "create_refund"])
            self.assertEqual(calls[1]["headers"]["X-Tomato-Chaos"], "fail-provider=one")
            self.assertEqual(calls[0]["headers"]["X-Tomato-Run-Id"], calls[1]["headers"]["X-Tomato-Run-Id"])

    def test_eval_runs_full_matrix_once_and_keeps_order_data_intact(self):
        async def models(*args, **kwargs):
            return httpx.Response(200, json={"data": [{"id": "small"}, {"id": "other"}]})

        requests = []

        async def fake(client, url, **kwargs):
            requests.append(kwargs)
            headers = kwargs["headers"]
            self.assertEqual(headers["X-Tomato-Internal"], os.environ["TOMATO_INTERNAL_TOKEN"])
            model = kwargs["json"]["model"]
            facts = json.loads(kwargs["json"]["messages"][-1]["content"])
            action = {"eligible": "REFUND" if facts["confirmed"] else "ASK",
                      "not_found": "REVIEW", "refunded": "DUPLICATE",
                      "ineligible": "DENY"}[facts["status"]]
            if model == "other" and action == "ASK":
                return httpx.Response(429)
            return httpx.Response(200, json={"choices": [{"message": {"content": action}}]},
                                  headers={"x-request-id": str(len(requests)), "x-tomato-cost-inr": "0.01"})

        with TestClient(self.admin) as admin, patch.object(httpx.AsyncClient, "get", models), \
                patch.object(httpx.AsyncClient, "post", fake):
            run = admin.post("/api/evals", json={}).json()
            self.assertEqual(run["status"], "queued")
            asyncio.run(evals.run_next())
            asyncio.run(evals.run_next())
            result = admin.get("/api/evals/" + run["id"]).json()
            self.assertEqual(result["status"], "completed")
            self.assertEqual(len(result["results"]), 4)
            self.assertEqual(result["completed"], run["total"])
            self.assertEqual(len(requests), run["total"])
            self.assertEqual(len(result["samples"]), run["total"])
            for row in result["results"]:
                self.assertEqual(row["errors"], 0 if row["model"] == "small" else 1)
                self.assertAlmostEqual(row["accuracy"], 1 - row["errors"] / row["samples"])
            self.assertEqual(agent.orders()["orders"][0]["status"], "eligible")
