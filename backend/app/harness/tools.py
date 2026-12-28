"""ToolDispatcher：SimpleAgent 的 Harness 包装。

在原生 function calling 循环外补两层：
- BudgetController 计数（轮数/调用次数），由 SimpleAgent 在执行每批工具时记账
- ToolCallRecord 调用留痕（供后续可观测与工具健康统计）

SimpleAgent 本体不改行为：dispatcher 在外层持有 agent 与预算。
"""
from __future__ import annotations

from typing import Any, Optional

from .budget import BudgetController, BudgetExceeded
from .idempotency import ToolResultStore
from .protocol import ToolCallRecord


class ToolDispatcher:
    """持有 SimpleAgent、BudgetController 与可选幂等结果存储，统一运行入口。"""

    def __init__(
        self,
        agent: Any,
        budget: BudgetController | None = None,
        *,
        idempotency_store: Optional[ToolResultStore] = None,
        idempotency_scope: str = "",
    ):
        self._agent = agent
        self._budget = budget or BudgetController()
        self._idempotency_store = idempotency_store
        self._idempotency_scope = idempotency_scope

    @property
    def budget(self) -> BudgetController:
        return self._budget

    def list_tools(self) -> list[str]:
        return self._agent.list_tools()

    def add_tool(self, tool: Any, auto_expand: bool = True) -> None:
        self._agent.add_tool(tool, auto_expand=auto_expand)

    def run(self, input_text: str, **kwargs: Any) -> str:
        """运行一轮 Agent 任务；预算与跨运行工具幂等由 Harness 统一管理。

        max_tool_iterations 若未显式传入，采用预算策略值（等价于原默认 3）。
        """
        if kwargs.get("max_tool_iterations") is None:
            kwargs["max_tool_iterations"] = self._budget.policy.max_iterations or 3
        if self._idempotency_store is not None and "idempotency_store" not in kwargs:
            kwargs["idempotency_store"] = self._idempotency_store
        if self._idempotency_scope and "idempotency_scope" not in kwargs:
            kwargs["idempotency_scope"] = self._idempotency_scope
        try:
            return self._agent.run(input_text, budget=self._budget, **kwargs)
        except BudgetExceeded:
            # 触顶与 no_progress 熔断留痕由 BudgetController 统一记录，这里只上抛给终止判定
            raise
