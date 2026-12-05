"""LLM 成本账单 2.1 测试：用量解析 / 估价 / 归属 / 预算 / 聚合 / 管理端可见性。"""
import os
import sqlite3
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from app.api.auth import AuthMiddleware
from app.api.routes import admin_llm, auth
from app.config import get_settings
from app.infrastructure import llm_meter
from app.infrastructure.database import application_database
from app.infrastructure.llm_client import LLMClient
from app.services.auth_service import auth_service


def _usage(prompt=11, completion=7, cached=3):
    return SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion,
                           total_tokens=prompt + completion,
                           prompt_tokens_details=SimpleNamespace(cached_tokens=cached))


def _response(content="好的", usage=None):
    message = SimpleNamespace(content=content, tool_calls=None, reasoning_content=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason="stop")],
                           usage=usage)


def _chunk(content=None, usage=None, finish=None):
    delta = SimpleNamespace(content=content, reasoning_content=None, tool_calls=None)
    choices = [SimpleNamespace(delta=delta, finish_reason=finish)] if content is not None else []
    return SimpleNamespace(choices=choices, usage=usage)


class _FakeStream:
    def __init__(self, chunks):
        self._chunks = chunks

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def __iter__(self):
        return iter(self._chunks)


class _Completions:
    def __init__(self, handler):
        self._handler = handler
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self._handler(kwargs)


def _client(handler):
    client = LLMClient(model="test-model", api_key="k", base_url="http://example.invalid/v1", purpose=None)
    completions = _Completions(handler)
    fake = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    client._client = fake
    client._direct_client = fake
    return client, completions


class _MeterBase(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "usage.db"
        for patcher in (
            mock.patch.dict(os.environ, {"LLM_METER_ENABLED": "true"}),
            mock.patch.object(application_database, "path", self.db),
            mock.patch.object(get_settings(), "llm_price_json", ""),
            mock.patch.object(get_settings(), "llm_daily_budget_yuan", 0),
            mock.patch.object(get_settings(), "llm_daily_budget_yuan_per_user", 0),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        llm_meter._price_cache.clear()
        self.addCleanup(llm_meter._price_cache.clear)

    def rows(self):
        llm_meter.store().initialize()
        db = sqlite3.connect(self.db)
        try:
            db.row_factory = sqlite3.Row
            return [dict(r) for r in db.execute("SELECT * FROM llm_usage ORDER BY id")]
        finally:
            db.close()

    def set_price(self, payload):
        get_settings().llm_price_json = payload
        llm_meter._price_cache.clear()


class MeteringTests(_MeterBase):
    def test_non_stream_usage_is_recorded_verbatim(self):
        client, _ = _client(lambda kwargs: _response("答案", usage=_usage(120, 30, 64)))
        result = client.invoke([{"role": "user", "content": "hi"}])
        self.assertEqual(result, "答案")
        row = self.rows()[0]
        self.assertEqual((row["prompt_tokens"], row["completion_tokens"]), (120, 30))
        self.assertEqual(row["total_tokens"], 150)
        self.assertEqual(row["cached_tokens"], 64)
        self.assertEqual(row["estimated"], 0)
        self.assertEqual(row["ok"], 1)
        self.assertEqual(row["stream"], 0)

    def test_stream_requests_usage_and_reads_final_chunk(self):
        def handler(kwargs):
            self.assertIs(kwargs["stream"], True)
            self.assertEqual(kwargs["stream_options"], {"include_usage": True})
            return _FakeStream([_chunk("你"), _chunk("好", finish="stop"),
                                SimpleNamespace(choices=[], usage=_usage(200, 40, 128))])

        client, _ = _client(handler)
        client._proxy_broken = True  # 直连流式：以前这条路径完全没有计量
        text = client.invoke([{"role": "user", "content": "hi"}])
        self.assertEqual(text, "你好")
        row = self.rows()[0]
        self.assertEqual((row["prompt_tokens"], row["completion_tokens"]), (200, 40))
        self.assertEqual(row["stream"], 1)
        self.assertEqual(row["estimated"], 0)

    def test_stream_without_usage_falls_back_to_estimation(self):
        client, _ = _client(lambda kwargs: _FakeStream([_chunk("这是一段中文回复内容", finish="stop")]))
        client._proxy_broken = True
        client.invoke([{"role": "user", "content": "请写一段中文回复内容"}])
        row = self.rows()[0]
        self.assertEqual(row["estimated"], 1)
        self.assertGreater(row["prompt_tokens"], 0)
        self.assertGreater(row["completion_tokens"], 0)

    def test_stream_retries_without_usage_option_when_upstream_rejects_it(self):
        from openai import BadRequestError
        import httpx

        def handler(kwargs):
            if "stream_options" in kwargs:
                request = httpx.Request("POST", "http://example.invalid/v1/chat/completions")
                raise BadRequestError("unknown field stream_options", response=httpx.Response(400, request=request), body=None)
            return _FakeStream([_chunk("兼容", finish="stop")])

        client, completions = _client(handler)
        client._proxy_broken = True
        self.assertEqual(client.invoke([{"role": "user", "content": "hi"}]), "兼容")
        self.assertEqual(len(completions.calls), 2)
        self.assertNotIn("stream_options", completions.calls[1])
        self.assertEqual(self.rows()[0]["estimated"], 1)

    def test_failed_call_records_failure_without_tokens(self):
        def handler(kwargs):
            raise RuntimeError("上游 500")

        client, _ = _client(handler)
        with self.assertRaises(RuntimeError):
            client.invoke_result_once([{"role": "user", "content": "hi"}])
        row = self.rows()[0]
        self.assertEqual(row["ok"], 0)
        self.assertEqual(row["error_type"], "RuntimeError")
        self.assertEqual(row["prompt_tokens"], 0)
        self.assertIsNone(row["cost_micros"])

    def test_purpose_wins_over_context_and_unknown_is_explicit(self):
        self.set_price('{"test-model":{"in":2,"out":8}}')
        tagged = LLMClient(model="test-model", api_key="k", base_url="http://x", purpose="planner")
        tagged._client = SimpleNamespace(chat=SimpleNamespace(completions=_Completions(lambda kw: _response(usage=_usage(1, 1)))))
        with llm_meter.bound(feature="planning", job_id="job-1", user_id="user-1"):
            tagged.invoke([{"role": "user", "content": "hi"}])
            llm_meter.record(model="test-model", purpose=None, prompt_tokens=1, completion_tokens=1)
        first, second = self.rows()
        self.assertEqual(first["feature"], "planner")
        self.assertEqual(first["job_id"], "job-1")
        self.assertEqual(first["user_id"], "user-1")
        self.assertEqual(second["feature"], "planning")
        llm_meter.record(model="test-model", purpose=None, prompt_tokens=1, completion_tokens=1)
        self.assertEqual(self.rows()[-1]["feature"], "unknown")


class PricingTests(_MeterBase):
    def test_cost_uses_micro_yuan_without_float_error(self):
        self.set_price('{"test-model":{"in":2,"out":8}}')
        # 100 万输入 + 100 万输出 = 2 + 8 = 10 元 = 10_000_000 微元
        self.assertEqual(llm_meter.cost_micros("test-model", 1_000_000, 1_000_000), 10_000_000)
        self.assertEqual(llm_meter.cost_micros("test-model", 1500, 500), 1500 * 2 + 500 * 8)

    def test_fractional_price_rounds_half_up(self):
        self.set_price('{"test-model":{"in":0.5,"out":1.5}}')
        self.assertEqual(llm_meter.cost_micros("test-model", 3, 1), 3)  # 1.5 + 1.5 = 3.0
        self.assertEqual(llm_meter.cost_micros("test-model", 5, 1), 4)  # 2.5 + 1.5 = 4.0
        self.set_price('{"test-model":{"in":0.5,"out":0.5}}')
        self.assertEqual(llm_meter.cost_micros("test-model", 1, 0), 1)  # 0.5 → 四舍五入为 1

    def test_unpriced_model_stays_null_and_is_counted(self):
        llm_meter.record(model="unknown-model", purpose="planning", prompt_tokens=10, completion_tokens=5)
        row = self.rows()[0]
        self.assertIsNone(row["cost_micros"])
        summary = llm_meter.store().summary(7)
        self.assertEqual(summary["range"]["unpriced_calls"], 1)
        self.assertFalse(summary["range"]["cost_known"])
        self.assertFalse(llm_meter.pricing_view()["configured"])

    def test_default_price_bucket_covers_new_models(self):
        self.set_price('{"test-model":{"in":2,"out":8},"default":{"in":1,"out":2}}')
        self.assertEqual(llm_meter.cost_micros("brand-new", 100, 100), 300)


class BudgetTests(_MeterBase):
    def test_gate_stays_off_when_price_missing(self):
        get_settings().llm_daily_budget_yuan = 1
        llm_meter.record(model="test-model", purpose="planning", prompt_tokens=999999, completion_tokens=999999)
        state = llm_meter.budget_status()
        self.assertFalse(state["enabled"])
        self.assertTrue(state["configured"])
        llm_meter.enforce_budget("user-1")  # 不抛异常：没有单价就不可能算钱

    def test_gate_rejects_when_daily_budget_exceeded(self):
        self.set_price('{"test-model":{"in":1,"out":1}}')
        get_settings().llm_daily_budget_yuan = 1
        llm_meter.record(model="test-model", purpose="planning", prompt_tokens=600_000, completion_tokens=600_000)
        with self.assertRaises(HTTPException) as ctx:
            llm_meter.enforce_budget("user-1")
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertIn("明日 0 点恢复", ctx.exception.detail)

    def test_gate_allows_when_under_budget_and_ignores_yesterday(self):
        self.set_price('{"test-model":{"in":1,"out":1}}')
        get_settings().llm_daily_budget_yuan = 1
        llm_meter.store().add({
            "user_id": None, "job_id": None, "feature": "planning", "model": "test-model",
            "prompt_tokens": 5_000_000, "completion_tokens": 0, "total_tokens": 5_000_000,
            "cached_tokens": 0, "estimated": 0, "stream": 0, "ok": 1, "error_type": None,
            "latency_ms": 10, "cost_micros": 5_000_000, "created_at": int(time.time()) - 2 * 86400,
        })
        llm_meter.enforce_budget("user-1")
        self.assertEqual(llm_meter.store().spent_today_micros(), 0)

    def test_per_user_budget_only_counts_that_user(self):
        self.set_price('{"test-model":{"in":1,"out":1}}')
        get_settings().llm_daily_budget_yuan_per_user = 0.5
        with llm_meter.bound(user_id="alice"):
            llm_meter.record(model="test-model", purpose="planning", prompt_tokens=600_000, completion_tokens=0)
        llm_meter.enforce_budget("bob")
        with self.assertRaises(HTTPException):
            llm_meter.enforce_budget("alice")


class AggregationTests(_MeterBase):
    def test_summary_groups_by_day_feature_and_model(self):
        with llm_meter.bound(job_id="job-a", user_id="u1"):
            llm_meter.record(model="m-a", purpose="planning", prompt_tokens=100, completion_tokens=20)
        with llm_meter.bound(job_id="job-b", user_id="u1"):
            llm_meter.record(model="m-b", purpose="chat", prompt_tokens=50, completion_tokens=10)
        summary = llm_meter.store().summary(7)
        self.assertEqual(summary["range"]["calls"], 2)
        self.assertEqual(summary["range"]["jobs"], 2)
        self.assertEqual(summary["range"]["total_tokens"], 180)
        self.assertEqual({row["feature"] for row in summary["by_feature"]}, {"planning", "chat"})
        self.assertEqual({row["model"] for row in summary["by_model"]}, {"m-a", "m-b"})
        self.assertEqual(len(summary["daily"]), 1)
        self.assertEqual(summary["daily"][0]["calls"], 2)

    def test_recent_returns_newest_first(self):
        llm_meter.record(model="m", purpose="planning", prompt_tokens=1, completion_tokens=1)
        llm_meter.record(model="m", purpose="tips", prompt_tokens=2, completion_tokens=2)
        items = llm_meter.store().recent(10)
        self.assertEqual([item["feature"] for item in items], ["tips", "planning"])


class AdminVisibilityTests(_MeterBase):
    def setUp(self):
        super().setUp()
        auth_service.initialize()
        self.admin = auth_service.create_user("boss", "fixture-password", role="admin")
        self.plain = auth_service.create_user("plain", "fixture-password")
        app = FastAPI()
        app.add_middleware(AuthMiddleware)
        app.include_router(auth.router, prefix="/api")
        app.include_router(auth.admin_router, prefix="/api")
        app.include_router(admin_llm.router, prefix="/api")
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def login(self, username):
        response = self.client.post("/api/auth/login",
                                    json={"username": username, "password": "fixture-password"})
        self.assertEqual(response.status_code, 200)

    def test_usage_is_admin_only(self):
        llm_meter.record(model="m", purpose="planning", prompt_tokens=10, completion_tokens=5)
        self.assertEqual(self.client.get("/api/admin/llm/usage").status_code, 401)
        self.login("plain")
        self.assertEqual(self.client.get("/api/admin/llm/usage").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/llm/usage/recent").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/llm/budget").status_code, 403)
        self.client.cookies.clear()
        self.login("boss")
        payload = self.client.get("/api/admin/llm/usage", params={"days": 7}).json()
        self.assertEqual(payload["range"]["calls"], 1)
        self.assertIn("pricing", payload)
        self.assertIn("budget", payload)
        recent = self.client.get("/api/admin/llm/usage/recent").json()["items"]
        self.assertEqual(recent[0]["feature"], "planning")
        self.assertEqual(self.client.get("/api/admin/llm/budget").status_code, 200)


if __name__ == "__main__":
    unittest.main()
