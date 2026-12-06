"""结构化输出：JSON Schema 约束解码 + 三级降级。

为什么需要：`response_format={"type": "json_object"}` 只保证"是合法 JSON"，不保证
键名与层级。同一个请求可能返回 `{"day1": [...], "day2": [...]}` 而不是契约里的
`{"days": [...]}`——JSON 能解析、业务结构是错的，属于不报错的错。

三级降级（每级都记 `llm/structured_fallback` 事件，fallback 率可观测）：

1. `json_schema` + `strict`：上游按 schema 约束解码，结构错误在解码阶段被排除；
2. `json_object`：上游拒绝 schema（400）时退一步，至少保证是合法 JSON；
3. 纯文本：仍不支持就退回原解析器，老路径永远可用。

strict 是硬约束而不是建议，不满足会直接 400：

- 每个 object 都要 `additionalProperties: false`；
- `required` 必须列出全部 `properties`，一个都不能少。

pydantic 默认把"有默认值"的字段放进非必填，所以 `to_strict_schema` 把它们改成
必填 + 允许 null：模型仍可选择不表达，但不能省略键。调用方交给 pydantic 校验前
用 `strip_nulls` 去掉 null，让默认值生效。

开关：`LLM_STRUCTURED_OUTPUT=false` 时所有调用退回纯文本单发，等价旧行为。
"""

from __future__ import annotations

import copy
import os
from dataclasses import dataclass
from typing import Any, Optional

from openai import BadRequestError

# 降级只针对"这个参数/这种解码方式不被支持"，不能把超时或超长上下文也重试一遍。
_UNSUPPORTED_MARKERS = (
    "response_format",
    "json_schema",
    "json schema",
    "json_object",
    "json object",
    "unsupported",
    "not support",
    "invalid_request_error",
)
_FATAL_MARKERS = (
    "context length",
    "maximum context",
    "too many tokens",
    "insufficient quota",
    "invalid api key",
)


@dataclass
class StructuredCall:
    """一次结构化调用的结果：正文 + 实际生效的层级。"""

    content: str
    stage: str
    result: Any = None


def structured_enabled() -> bool:
    raw = (os.getenv("LLM_STRUCTURED_OUTPUT") or "true").strip().lower()
    return raw not in {"0", "false", "no", "off"}


# ---------------------------------------------------------------------------
# schema 规范化
# ---------------------------------------------------------------------------
def _allows_null(node: dict) -> bool:
    if node.get("type") == "null":
        return True
    if node.get("type") == ["null"]:
        return True
    for key in ("anyOf", "oneOf"):
        branches = node.get(key)
        if isinstance(branches, list) and any(_allows_null(b) for b in branches if isinstance(b, dict)):
            return True
    return False


def _nullable(node: dict) -> dict:
    if _allows_null(node):
        return node
    return {"anyOf": [node, {"type": "null"}]}


def _normalize(node: Any) -> Any:
    if isinstance(node, list):
        return [_normalize(item) for item in node]
    if not isinstance(node, dict):
        return node

    out: dict = {}
    for key, value in node.items():
        if key in ("properties", "required", "additionalProperties", "$defs"):
            continue
        out[key] = _normalize(value)

    if "$defs" in node and isinstance(node["$defs"], dict):
        out["$defs"] = {name: _normalize(sub) for name, sub in node["$defs"].items()}

    properties = node.get("properties")
    if isinstance(properties, dict):
        originally_required = set(node.get("required") or [])
        normalized: dict = {}
        for name, sub in properties.items():
            candidate = _normalize(sub)
            # strict 要求全量必填；原本可选的字段补 null 分支，避免模型为凑字段编内容。
            if name not in originally_required:
                candidate = _nullable(candidate)
            normalized[name] = candidate
        out["properties"] = normalized
        out["required"] = list(properties)
        out["additionalProperties"] = False
    elif node.get("type") == "object":
        out["additionalProperties"] = False
    return out


def to_strict_schema(schema: dict) -> dict:
    """把 pydantic 生成的 schema 规范化成上游 strict 模式能接受的形状。

    只读入参，返回新对象——同一个 schema 会被多次调用复用，不能就地改写。
    """
    if not isinstance(schema, dict):
        raise TypeError("结构化输出需要 dict 形式的 JSON Schema")
    return _normalize(copy.deepcopy(schema))


def strip_nulls(value: Any) -> Any:
    """递归去掉 None：strict schema 里可空字段由模型输出 null，pydantic 侧用默认值兜底。"""
    if isinstance(value, dict):
        return {key: strip_nulls(sub) for key, sub in value.items() if sub is not None}
    if isinstance(value, list):
        return [strip_nulls(sub) for sub in value]
    return value


# ---------------------------------------------------------------------------
# 调用
# ---------------------------------------------------------------------------
_METHOD_ORDER = {
    "once": ("invoke_result_once", "invoke_result", "invoke"),
    "result": ("invoke_result", "invoke"),
    "text": ("invoke",),
}


def _text_of(result: Any) -> str:
    if isinstance(result, str):
        return result
    content = getattr(result, "content", None)
    if content is None:
        return ""
    return content if isinstance(content, str) else str(content)


def _call(llm, messages: list[dict], options: dict, mode: str) -> Any:
    """按需选最省的一次性入口；测试替身只有 invoke 时自动退到 invoke。"""
    for name in _METHOD_ORDER.get(mode, _METHOD_ORDER["text"]):
        if callable(getattr(type(llm), name, None)):
            return getattr(llm, name)(messages, **options)
    return llm.invoke(messages, **options)


def _is_unsupported(exc: BaseException) -> bool:
    text = str(exc).lower()
    if any(marker in text for marker in _FATAL_MARKERS):
        return False
    if isinstance(exc, BadRequestError):
        return True
    return any(marker in text for marker in _UNSUPPORTED_MARKERS)


def _emit_fallback(name: str, stage: str, exc: BaseException) -> None:
    try:
        from .task_trace import emit

        emit("llm", "structured_fallback", "retrying",
             name=name, stage=stage, error_type=type(exc).__name__)
    except Exception:  # 埋点失败绝不影响主链路
        pass


def invoke_structured(
    llm,
    messages: list[dict],
    *,
    schema: Optional[dict] = None,
    name: str = "structured",
    mode: str = "once",
    **kwargs: Any,
) -> StructuredCall:
    """按 schema 约束调用模型，失败逐级降级；返回正文与生效层级。

    `schema=None` 表示只要求"是合法 JSON"（两级：json_object → 文本）。修订解析
    刻意保留宽容解析（兼容 planPatch 等键名变体），不强加结构契约。
    """
    if not structured_enabled():
        return StructuredCall(content=_text_of(_call(llm, messages, dict(kwargs), mode)), stage="text")

    attempts: list[tuple[str, dict]] = []
    if schema is not None:
        attempts.append((
            "json_schema",
            {"response_format": {"type": "json_schema",
                                 "json_schema": {"name": name, "strict": True,
                                                 "schema": to_strict_schema(schema)}}},
        ))
    attempts.append(("json_object", {"response_format": {"type": "json_object"}}))
    attempts.append(("text", {}))

    for index, (stage, extra) in enumerate(attempts):
        try:
            result = _call(llm, messages, {**kwargs, **extra}, mode)
        except Exception as exc:
            if index == len(attempts) - 1 or not _is_unsupported(exc):
                raise
            _emit_fallback(name, stage, exc)
            continue
        return StructuredCall(content=_text_of(result), stage=stage, result=result)

    raise RuntimeError("结构化调用未产生结果")  # 理论上不可达
