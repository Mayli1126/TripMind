"""Agent Harness：规划/修订双图共用的工程脚手架。

五件套已真收编，行为与收编前等价（提示词逐字节一致、预算上限与原默认值一致）：
- ContextBuilder  (context.py)  提示词组装的唯一入口，组装即登记溯源并 emit 事件
- ToolDispatcher  (tools.py)   SimpleAgent 工具循环入口，注入预算
- ActVerifier     (verify.py)  验证入口门面（委托 TripQualityService）
- RecoveryPolicy  (recovery.py) 按失败类别给出恢复链并按链调度
- BudgetController(budget.py)  轮数/调用次数预算，由 SimpleAgent 执行每批工具时记账

设计约定：harness 只依赖模型层与基础设施，不依赖服务/图模块——依赖方向是
graphs/services -> harness -> models。见 docs/agent-arch-plan.md。
"""
from .budget import BudgetController, BudgetPolicy, BudgetExceeded, NoProgressExceeded
from .context import ContextBuilder
from .idempotency import (
    CallbackToolResultStore,
    MemoryToolResultStore,
    ToolResultStore,
    make_tool_idempotency_key,
)
from .protocol import PromptContext, ToolCallRecord, Verdict
from .recovery import RecoveryPolicy, RecoveryAction
from .tools import ToolDispatcher
from .verify import ActVerifier

__all__ = [
    "BudgetController", "BudgetPolicy", "BudgetExceeded", "NoProgressExceeded",
    "CallbackToolResultStore", "MemoryToolResultStore", "ToolResultStore",
    "make_tool_idempotency_key",
    "ContextBuilder", "PromptContext", "ToolCallRecord", "Verdict",
    "RecoveryPolicy", "RecoveryAction", "ToolDispatcher", "ActVerifier",
]
