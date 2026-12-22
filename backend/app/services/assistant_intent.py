"""行程页对话的意图路由：回答问题，还是修改行程。

问答 Agent 只负责基于用户问题作答；识别到修改请求时，这里只产出交给
修订 Agent（RevisionGraph）的自包含指令，不在问答里生成修改草稿或改计划。
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from functools import lru_cache

from ..infrastructure.llm_client import LLMClient

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AssistantIntent:
    """route=answer 交给问答 Agent；route=modify 附带交给修订 Agent 的指令。"""

    route: str = "answer"
    instruction: str = ""


class AssistantRouteError(ValueError):
    """路由模型没有返回可解析的结果；调用方决定降级或报错。"""


_ROUTER_PROMPT = """你是行程对话的意图路由器。判断用户最新一条消息是要回答问题，还是要求修改当前行程，只输出一个 JSON 对象。

- 询问、解释、评价、建议、寒暄、查询天气/营业时间/交通等，不需要改动当前行程 → {"intent":"answer"}
- 明确要求改动当前行程（增删换景点、移动/排序景点、改时间/时长/预算/住宿、重排某天等）→ {"intent":"modify","instruction":"..."}
- 带“帮我/能不能/可以”但实质是要求改动的，算 modify；只在询问原因、是否可行、假设会怎样，算 answer。

modify 时 instruction 的要求：
- 整理成一句自包含、可执行的修改要求；
- 尽量保留用户原话里的景点名、日期、数值和方向，不要扩写新要求，不要替用户决定未说的事；
- 结合最近对话补全“它/刚才那个”等指代；
- 不超过 1000 字。

只返回 JSON，不要输出其他文字。"""


@lru_cache(maxsize=1)
def _router_client() -> LLMClient:
    model = (os.getenv("LLM_ROUTE_MODEL") or os.getenv("LLM_PATCH_MODEL")
             or os.getenv("LLM_CHAT_MODEL") or "").strip()
    # 指令最长 1000 字，输出预算要能容纳它，截断会让路由失败。
    return LLMClient(model=model or None, temperature=0.2, max_tokens=1200,
                     purpose="assistant_route")


def _last_user_message(messages: list[dict]) -> str:
    for message in reversed(messages):
        if message.get("role") == "user":
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                return content.strip()
    return ""


def parse_route(raw: str, messages: list[dict] | None = None) -> AssistantIntent:
    if not isinstance(raw, str) or not raw.strip():
        raise AssistantRouteError("empty_response")
    start = raw.find("{")
    if start < 0:
        raise AssistantRouteError("missing_json")
    try:
        # 容忍代码围栏或前后说明文字，只接受第一个完整 JSON 对象。
        data, _ = json.JSONDecoder().raw_decode(raw[start:])
    except ValueError as exc:
        raise AssistantRouteError("invalid_json") from exc
    if not isinstance(data, dict):
        raise AssistantRouteError("invalid_json")
    intent = data.get("intent")
    if intent == "answer":
        return AssistantIntent(route="answer")
    if intent != "modify":
        raise AssistantRouteError("invalid_intent")
    instruction = str(data.get("instruction") or "").strip()
    # 模型没整理出指令时，直接用用户原话，避免把修改请求当成问题回答。
    if not instruction:
        instruction = _last_user_message(messages or [])
    if not instruction:
        raise AssistantRouteError("missing_instruction")
    return AssistantIntent(route="modify", instruction=instruction)


def route_assistant_message(messages: list[dict]) -> AssistantIntent:
    """判断本轮意图；修改请求整理成指令交给修订 Agent。模型异常原样上抛。"""
    recent = messages[-8:]
    raw = _router_client().invoke([
        {"role": "system", "content": _ROUTER_PROMPT},
        {"role": "user", "content": "最近对话：\n" + json.dumps(recent, ensure_ascii=False)},
    ])
    return parse_route(raw, recent)
