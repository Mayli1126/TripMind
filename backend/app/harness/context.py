"""ContextBuilder：上下文组装的统一入口（阶段一：溯源记录，不改组装）。

阶段一职责：把三处散装的 prompt 组装来源登记为 PromptContext，供 trace 与
后续迁移对账；组装本体仍在原调用点。阶段二将把组装本体迁入本模块，
以等价性测试（prompt 逐字节一致）保证迁移安全。
"""
from __future__ import annotations

from .protocol import PromptContext

# 现存三处组装点的登记表：task -> 模板键（与 prompt_templates.PROMPT_VERSIONS 对齐）
_KNOWN_TASKS = {
    "arrangement": "planner_arrangement",
    "revision_parse": "revision_parse",
    "day_regenerate": "day_regenerate",
}


class ContextBuilder:
    """记录/构建模型调用的 PromptContext。"""

    def describe(self, task: str, *, payload_keys: tuple[str, ...] = (),
                 summary: str = "", preferences_count: int = 0,
                 extras: dict | None = None) -> PromptContext:
        """登记一次调用的上下文来源（阶段一：仅溯源，不改行为）。"""
        if task not in _KNOWN_TASKS:
            raise ValueError(f"未知任务标识: {task}，已知: {sorted(_KNOWN_TASKS)}")
        return PromptContext(
            task=task,
            template=_KNOWN_TASKS[task],
            payload_keys=tuple(payload_keys),
            summary_chars=len(summary or ""),
            preferences_count=int(preferences_count),
            extras=dict(extras or {}),
        )
