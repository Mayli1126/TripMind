"""Harness 数据契约：五件套之间传递的结构化对象。

只用 dataclass 与基础类型，不依赖业务模型——保持 Harness 层可独立测试。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Optional


@dataclass
class PromptContext:
    """一次模型调用的上下文溯源描述（阶段一仅记录来源，不改变组装结果）。"""

    task: str                       # 任务标识：arrangement / revision_parse / day_regenerate / ...
    template: Optional[str] = None  # prompt_templates.PROMPT_VERSIONS 中的模板键
    payload_keys: tuple[str, ...] = ()
    summary_chars: int = 0          # 注入的会话摘要长度
    preferences_count: int = 0      # 注入的用户偏好条数
    extras: dict[str, Any] = field(default_factory=dict)


@dataclass
class ToolCallRecord:
    """一次工具调用的完整记录（供 BudgetController 计数与后续可观测）。"""

    tool: str
    arguments_preview: str = ""
    ok: bool = True
    duration_ms: int = 0
    error_kind: Optional[str] = None  # 阶段三错误契约: retryable / fatal / degraded


@dataclass
class Verdict:
    """ActVerifier 对一次生成结果的判定。"""

    passed: bool
    kind: Literal["structure", "quality", "fact"] = "quality"
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    repaired: bool = False          # 是否已触发恢复动作
