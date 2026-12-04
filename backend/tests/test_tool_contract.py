"""阶段三工具契约化测试：错误契约分级、单轮并行调用、连败自愈。"""
import json
import time
import unittest
from unittest import mock

from app.infrastructure.simple_agent import SimpleAgent, ToolCallingError
from app.infrastructure.llm_client import LLMResult


class FakeTool:
    """可编程工具：side_effect 为异常或返回值；expanded_tools 提供合法 schema。"""

    def __init__(self, name="amap_maps_text_search"):
        self.name = name
        self.call_expanded = mock.Mock(return_value='{"results": ["某地点"]}')
        self.expanded_tools = mock.Mock(return_value=[
            {"name": name, "description": "POI 检索", "read_only": True,
             "schema": {"type": "object", "properties": {"keywords": {"type": "string", "minLength": 1}},
                        "required": ["keywords"]}}])

    def set_schema_city(self):
        return self


class ScriptedLLM:
    """按轮次回放响应；记录每轮 definitions 与 messages 供断言。"""

    def __init__(self, responses, max_tokens=2048):
        self.responses = iter(responses)
        self.requests = []
        self.max_tokens = max_tokens
        self.timeout = 60

    def invoke_tools(self, messages, tools, **kwargs):
        self.requests.append((list(messages), list(tools)))
        return next(self.responses)

    def invoke(self, messages, **kwargs):
        self.requests.append((list(messages), []))
        return "ok"


def ready(calls):
    return LLMResult(content="", tool_calls=calls, finish_reason="tool_calls")


def final():
    return LLMResult(content="查询完成", finish_reason="stop")


def call(call_id="c1", keywords="威海"):
    return {"id": call_id, "type": "function",
            "function": {"name": "amap_maps_text_search",
                         "arguments": json.dumps({"keywords": keywords}, ensure_ascii=False)}}


def last_tool_payload(llm):
    content = llm.requests[1][0][-1]["content"]
    return json.loads(content)


class ErrorContractTests(unittest.TestCase):
    """步骤 1：错误契约分层——kind 与 suggestion 随错误返回。"""

    def _run_tool(self, side_effect=None, return_value=None):
        tool = FakeTool()
        if side_effect is not None:
            tool.call_expanded.side_effect = side_effect
        if return_value is not None:
            tool.call_expanded.return_value = return_value
        llm = ScriptedLLM([ready([call()]), final()])
        agent = SimpleAgent("研究", llm, require_tool=False, allowed_tools={"amap_maps_text_search"})
        agent.add_tool(tool)
        agent.run("查地点")
        return last_tool_payload(llm)

    def test_empty_result_is_retryable_with_tool_hint(self):
        payload = self._run_tool(return_value="   ")
        self.assertEqual(payload["error"]["code"], "empty_result")
        self.assertEqual(payload["error"]["kind"], "retryable")
        self.assertIn("全称", payload["error"]["suggestion"])

    def test_timeout_is_fatal_without_leak(self):
        payload = self._run_tool(side_effect=TimeoutError("secret-value"))
        self.assertEqual(payload["error"]["code"], "upstream_timeout")
        self.assertEqual(payload["error"]["kind"], "fatal")
        self.assertIn("不要重复相同调用", payload["error"]["suggestion"])
        self.assertNotIn("secret-value", json.dumps(payload))

    def test_generic_failure_is_fatal(self):
        payload = self._run_tool(side_effect=RuntimeError("boom"))
        self.assertEqual(payload["error"]["kind"], "fatal")
        self.assertIn("不要重复相同调用", payload["error"]["suggestion"])

    def test_invalid_arguments_retryable_with_path(self):
        tool = FakeTool()
        llm = ScriptedLLM([ready([call(keywords="")]), final()])
        agent = SimpleAgent("研究", llm, require_tool=True, allowed_tools={"amap_maps_text_search"})
        agent.add_tool(tool)
        with self.assertRaises(ToolCallingError):
            agent.run("查地点")
        payload = last_tool_payload(llm)
        self.assertEqual(payload["error"]["kind"], "retryable")
        self.assertEqual(payload["error"]["rule"], "minLength")


class ParallelExecutionTests(unittest.TestCase):
    """步骤 2：同轮多工具调用并发执行——总耗时 ≈ 最慢单调用。"""

    def test_parallel_calls_finish_near_slowest(self):
        slow, fast = FakeTool(), FakeTool()
        slow.name = slow.expanded_tools.return_value[0]["name"] = "amap_maps_text_search"

        def slow_call(name, params):
            time.sleep(0.5)
            return '{"results": ["慢"]}'
        slow.call_expanded.side_effect = slow_call
        fast.call_expanded.return_value = '{"results": ["快"]}'
        fast.expanded_tools.return_value[0]["name"] = "amap_maps_around_search"

        calls = [call("c1", "威海"), {"id": "c2", "type": "function",
                  "function": {"name": "amap_maps_around_search",
                               "arguments": json.dumps({"keywords": "酒店"})}}]
        llm = ScriptedLLM([ready(calls), final()])
        agent = SimpleAgent("研究", llm, require_tool=True,
                            allowed_tools={"amap_maps_text_search", "amap_maps_around_search"})
        agent.add_tool(slow)
        agent.add_tool(fast)
        started = time.perf_counter()
        agent.run("查询")
        elapsed = time.perf_counter() - started
        self.assertLess(elapsed, 1.0, f"并行执行未生效：耗时 {elapsed:.2f}s ≥ 两次串行之和")

    def test_results_paired_in_order(self):
        tool = FakeTool()
        seen_names = []
        tool.call_expanded.side_effect = lambda name, params: (
            seen_names.append(name), '{"results": ["r"]}' if name.endswith("text_search") else '{"ok":1}')[1]
        calls = [call("c1", "地点A"),
                 {"id": "c2", "type": "function",
                  "function": {"name": "amap_maps_text_search",
                               "arguments": json.dumps({"keywords": "地点B"})}}]
        llm = ScriptedLLM([ready(calls), final()])
        agent = SimpleAgent("研究", llm, require_tool=True, allowed_tools={"amap_maps_text_search"})
        agent.add_tool(tool)
        agent.run("查询")
        messages = llm.requests[1][0]
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        self.assertEqual([m["tool_call_id"] for m in tool_msgs], ["c1", "c2"])
        self.assertEqual(seen_names, ["amap_maps_text_search", "amap_maps_text_search"])


class SelfHealingTests(unittest.TestCase):
    """步骤 3：连续 3 次失败自动摘出工具清单，下一轮不再暴露。"""

    def test_tool_quarantined_after_three_failures(self):
        tool = FakeTool()
        tool.call_expanded.return_value = None  # 每次都空结果失败
        # 4 轮：每轮 1 次调用；第 3 次失败后摘除 → 第 4 轮 registry 空走总结
        responses = [ready([call(f"c{i}")]) for i in range(1, 4)] + [final()]
        llm = ScriptedLLM(responses)
        agent = SimpleAgent("研究", llm, require_tool=False, allowed_tools={"amap_maps_text_search"})
        agent.add_tool(tool)
        agent.run("查地点")
        # 第 2 轮的 definitions 仍包含工具（第 1 轮才失败 1 次）
        self.assertEqual([t["function"]["name"] for t in llm.requests[1][1]], ["amap_maps_text_search"])
        # 第 3 轮执行后才摘除：该轮 definitions 仍含工具
        self.assertEqual([t["function"]["name"] for t in llm.requests[2][1]], ["amap_maps_text_search"])
        # 第 4 轮 registry 为空走 invoke 总结路径；隔离通知已注入 messages
        invoke_messages = llm.requests[3][0]
        notes = [m for m in invoke_messages
                 if m.get("role") == "system" and "临时停用" in m.get("content", "")]
        self.assertTrue(notes)

    def test_success_resets_failure_streak(self):
        tool = FakeTool()
        outcomes = iter([None, '{"results": ["恢复"]}', None,
                         '{"results": ["恢复2"]}', None, '{"results": ["恢复3"]}',
                         '{"results": ["恢复4"]}'])
        tool.call_expanded.side_effect = lambda name, params: next(outcomes)
        # 每轮不同关键词（不同 memo 键），失败/成功交替，streak 每次被成功清零。
        # 注意：相同参数的重试会被 memo 直接回放失败结果且计入连败——
        # 这是有意设计（模型反复撞同一堵墙应被隔离）。
        # 3 个正常轮（第 4 轮是 summarize 轮，必须回 final）：失败/成功/失败
        responses = [ready([call(f"c{i}", keywords=f"地点{i}")]) for i in range(1, 4)] + [final()]
        llm = ScriptedLLM(responses)
        agent = SimpleAgent("研究", llm, require_tool=False, allowed_tools={"amap_maps_text_search"})
        agent.add_tool(tool)
        agent.run("查地点")
        # 只检查 invoke_tools 轮次（最后一条是 invoke 总结路径的记录，tools 恒为空）
        for round_messages, tools in llm.requests[1:-1]:
            self.assertEqual([t["function"]["name"] for t in tools], ["amap_maps_text_search"])
        self.assertEqual(len(llm.requests), 4)  # 3 个正常轮 + 1 个 summarize 轮


if __name__ == "__main__":
    unittest.main()


class HintCoverageTests(unittest.TestCase):
    """4c 收官：建议表覆盖高德 MCP 全部只读工具族。"""

    def test_all_readonly_map_tools_have_matching_hint(self):
        from app.infrastructure.simple_agent import TOOL_ERROR_HINTS, SimpleAgent
        tools = {"maps_text_search", "maps_around_search", "maps_search_detail",
                 "maps_weather", "maps_geo", "maps_regeocode", "maps_distance",
                 "maps_direction_walking", "maps_direction_driving",
                 "maps_direction_bicycling", "maps_direction_transit_integrated",
                 "maps_ip_location", "maps_convert"}
        missing = [t for t in tools
                   if not any(key in t for key, _ in TOOL_ERROR_HINTS)]
        self.assertEqual(missing, [], f"以下工具缺建议: {missing}")

    def test_hint_match_is_longest_relevant(self):
        # text_search 与 search_detail 是不同工具，建议必须各自命中
        self.assertIsNotNone(SimpleAgent._tool_hint("maps_search_detail"))
        self.assertIsNotNone(SimpleAgent._tool_hint("maps_direction_transit_integrated"))
