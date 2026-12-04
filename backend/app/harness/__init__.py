"""Agent Harness：规划/修订双图共用的工程脚手架（阶段一骨架）。

五件套在本阶段为薄门面，内部委托既有实现，行为零变化：
- ContextBuilder  (context.py)  上下文组装（阶段二真收编）
- ToolDispatcher  (tools.py)   SimpleAgent 工具循环包装 + 调用记录
- ActVerifier     (verify.py)  委托 TripQualityService 的验证入口
- RecoveryPolicy  (recovery.py) 修复/回滚/降级策略描述
- BudgetController(budget.py)  轮数/调用次数预算（可注入 SimpleAgent）

设计约定：任何模块不得引入新行为；迁移以等价性测试为准（prompt 逐字节一致、
测试全绿）。见 docs/agent-arch-plan.md。
"""
from .budget import BudgetController, BudgetPolicy, BudgetExceeded
from .context import ContextBuilder
from .protocol import PromptContext, ToolCallRecord, Verdict
from .recovery import RecoveryPolicy, RecoveryAction
from .tools import ToolDispatcher
from .verify import ActVerifier

__all__ = [
    "BudgetController", "BudgetPolicy", "BudgetExceeded",
    "ContextBuilder", "PromptContext", "ToolCallRecord", "Verdict",
    "RecoveryPolicy", "RecoveryAction", "ToolDispatcher", "ActVerifier",
]
