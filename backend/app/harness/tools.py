"""ToolDispatcher：SimpleAgent 的 Harness 包装（阶段一）。

在原生 function calling 循环外补两层：
- BudgetController 计数（轮数/调用次数）
- ToolCallRecord 调用留痕（供后续可观测与工具健康统计）

SimpleAgent 本体不改行为：dispatcher 在外层持有 agent 与预算。
"""
from __future__ import annotations

import time
from typing import Any

from .budget import BudgetController, BudgetExceeded
from .protocol import ToolCallRecord


class ToolDispatcher:
    """持有 SimpleAgent 与 BudgetController，统一运行入口。"""

    def __init__(self, agent: Any, budget: BudgetController | None = None):
        self._agent = agent
        self._budget = budget or BudgetController()

    @property
    def budget(self) -> BudgetController:
        return self._budget

    def list_tools(self) -> list[str]:
        return self._agent.list_tools()

    def add_tool(self, tool: Any, auto_expand: bool = True) -> None:
        self._agent.add_tool(tool, auto_expand=auto_expand)

    def run(self, input_text: str, **kwargs: Any) -> str:
        """运行一轮 Agent 任务；预算由 BudgetController 显式计数。

        max_tool_iterations 若未显式传入，采用预算策略值（等价于原默认 3）。
        """
        if kwargs.get("max_tool_iterations") is None:
            kwargs["max_tool_iterations"] = self._budget.policy.max_iterations
        started = time.perf_counter()
        try:
            self._budget.begin_iteration()
            return self._agent.run(input_text, **kwargs)
        except BudgetExceeded:
            # 触顶留痕由 BudgetController 统一记录，这里只上抛给终止判定
            raise
