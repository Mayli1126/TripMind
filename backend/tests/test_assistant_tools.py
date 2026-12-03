"""assistant_tools：weather_query / web_research 与 SimpleAgent 挂载的离线测试。"""
from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import tempfile
import unittest
from unittest import mock

from app.infrastructure.llm_client import LLMResult
from app.models.schemas import WeatherInfo


class _TempDatabase:
    """用临时 SQLite 替换应用数据库，避免测试写入真实行程库。"""

    def __init__(self, path: str) -> None:
        self._path = path

    @contextlib.contextmanager
    def connection(self):
        # Windows 的 sqlite3.connect 需要文件路径，不能直接传目录。
        db = sqlite3.connect(self._path.rstrip("/\\") + "/assistant_tools.db")
        db.row_factory = sqlite3.Row
        try:
            yield db
            db.commit()
        finally:
            db.close()


class _StubSearchLLM:
    """联网研究模型替身：返回预设文本。"""

    def __init__(self, raw: str) -> None:
        self.raw = raw
        self.calls: list[dict] = []

    def invoke(self, messages, **kwargs):
        self.calls.append({"messages": messages, "kwargs": kwargs})
        return self.raw


def _base_env():
    old = {key: os.environ.get(key) for key in ("LLM_WEBSEARCH_MODEL", "WEB_RESEARCH_DAILY_LIMIT",
                                                "WEB_RESEARCH_CACHE_HOURS", "ASSISTANT_TOOLS_ENABLED")}
    os.environ["LLM_WEBSEARCH_MODEL"] = "stub-websearch"
    os.environ["WEB_RESEARCH_DAILY_LIMIT"] = "2"
    os.environ["WEB_RESEARCH_CACHE_HOURS"] = "1"
    return old


def _restore_env(old):
    for key, value in old.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


class WeatherQueryTests(unittest.TestCase):
    def test_weather_query_returns_forecast(self):
        forecast = WeatherInfo(date="2026-12-04", day_weather="晴", night_weather="多云",
                               day_temp=12, night_temp=4)
        with tempfile.TemporaryDirectory() as temp:
            with mock.patch("app.services.amap_service.get_amap_service") as factory:
                factory.return_value.get_weather.return_value = [forecast]
                from app.services.assistant_tools import _execute_weather
                result = json.loads(_execute_weather("weather_query", {"city": "武汉"}))
        self.assertTrue(result["ok"])
        self.assertEqual(result["forecast"][0]["day_weather"], "晴")

    def test_weather_query_missing_city(self):
        from app.services.assistant_tools import _execute_weather
        result = json.loads(_execute_weather("weather_query", {}))
        self.assertFalse(result["ok"])


class WebResearchTests(unittest.TestCase):
    def setUp(self):
        self._env = _base_env()
        self._temp = tempfile.TemporaryDirectory()
        self._patcher = mock.patch("app.services.assistant_tools.application_database",
                                   _TempDatabase(self._temp.name))
        self._patcher.start()

    def tearDown(self):
        self._patcher.stop()
        self._temp.cleanup()
        _restore_env(self._env)

    def test_structured_result_keeps_only_valid_sources(self):
        stub = _StubSearchLLM(json.dumps({
            "facts": [{"type": "opening_hours", "value": "周一闭馆",
                       "source_url": "https://example.com/a", "as_of": "2026-12-03"},
                      {"type": "price", "value": "免费", "source_url": "javascript:alert(1)"}],
            "suggestions": ["建议顺时针游览", "", "  "],
        }, ensure_ascii=False))
        with mock.patch("app.services.assistant_tools._websearch_llm", return_value=(stub, {})):
            from app.services.assistant_tools import _web_research
            data = json.loads(_web_research("武汉博物馆 周一是否闭馆"))
        self.assertEqual(data["mode"], "structured")
        self.assertTrue(data["facts"][0]["sourced"])
        self.assertFalse(data["facts"][1]["sourced"])
        self.assertEqual(data["facts"][1]["source_url"], "")
        self.assertEqual(data["suggestions"], ["建议顺时针游览"])
        # extra_body 透传：模型侧联网开关走 kwargs
        self.assertNotIn("extra_body", stub.calls[0]["kwargs"])

    def test_invalid_json_degrades_to_text(self):
        stub = _StubSearchLLM("这是普通文本回答，没有 JSON。")
        with mock.patch("app.services.assistant_tools._websearch_llm", return_value=(stub, {})):
            from app.services.assistant_tools import _web_research
            data = json.loads(_web_research("某地 樱花花期"))
        self.assertEqual(data["mode"], "text")
        self.assertEqual(data["facts"], [])

    def test_cache_hits_within_ttl(self):
        stub = _StubSearchLLM(json.dumps({"facts": [], "suggestions": []}, ensure_ascii=False))
        with mock.patch("app.services.assistant_tools._websearch_llm", return_value=(stub, {})):
            from app.services.assistant_tools import _web_research
            _web_research("同一问题")
            _web_research("同一问题")
        self.assertEqual(len(stub.calls), 1)  # 第二次命中缓存

    def test_daily_limit_exhausted(self):
        stub = _StubSearchLLM(json.dumps({"facts": [], "suggestions": []}, ensure_ascii=False))
        with mock.patch("app.services.assistant_tools._websearch_llm", return_value=(stub, {})):
            from app.services.assistant_tools import ToolUnavailable, _web_research
            _web_research("问题一")
            _web_research("问题二")
            with self.assertRaises(ToolUnavailable):
                _web_research("问题三")


class SimpleAgentMountTests(unittest.TestCase):
    """LocalToolAdapter 与 SimpleAgent 的鸭子类型互操作。"""

    def _run_agent(self, tool_executor):
        from app.infrastructure.simple_agent import SimpleAgent
        from app.services.assistant_tools import LocalToolAdapter

        class _StubLLM:
            def __init__(self):
                self.round = 0

            def invoke(self, messages, **kwargs):
                return "final"

            def invoke_tools(self, messages, tools, **kwargs):
                self.round += 1
                if self.round == 1:
                    return LLMResult(content="", tool_calls=[{
                        "id": "call-1", "type": "function",
                        "function": {"name": "weather_query", "arguments": '{"city":"武汉"}'},
                    }], finish_reason="tool_calls")
                return LLMResult(content="明天武汉晴，适合出行。", finish_reason="stop")

        adapter = LocalToolAdapter(
            name="tripmind_local", description="本地只读查询",
            tools=[{"name": "weather_query", "description": "查天气",
                    "schema": {"type": "object", "properties": {"city": {"type": "string"}},
                               "required": ["city"], "additionalProperties": False},
                    "read_only": True}],
            executor=tool_executor,
        )
        agent = SimpleAgent(name="trip_assistant", llm=_StubLLM(), system_prompt="测试")
        agent.add_tool(adapter)
        return agent.run("明天武汉天气怎么样", max_tool_iterations=2)

    def test_tool_round_trip_through_simple_agent(self):
        with mock.patch("app.services.amap_service.get_amap_service") as factory:
            factory.return_value.get_weather.return_value = [
                WeatherInfo(date="2026-12-04", day_weather="晴")]
            answer = self._run_agent(
                lambda name, args: json.dumps({"ok": True, "city": args.get("city")}, ensure_ascii=False))
        self.assertEqual(answer, "明天武汉晴，适合出行。")

    def test_tool_failure_returns_error_not_exception(self):
        answer = self._run_agent(lambda name, args: (_ for _ in ()).throw(RuntimeError("boom")))
        self.assertEqual(answer, "明天武汉晴，适合出行。")


if __name__ == "__main__":
    unittest.main()
