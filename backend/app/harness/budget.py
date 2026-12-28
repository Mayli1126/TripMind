"""BudgetController：统一轮数/调用次数预算（阶段一）。

现状问题：SimpleAgent 内部数轮数，provider_guard 管上游限流，两者互不知情。
本模块先把"单次运行预算"显式成策略对象，可注入 SimpleAgent；与 provider_guard
的对接（每 job 成本账单）在 v2 的 LLM 网关阶段接入。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .protocol import ToolCallRecord


class BudgetExceeded(RuntimeError):
    """预算耗尽：应停止工具循环并把原因带给终止判定。"""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class NoProgressExceeded(BudgetExceeded):
    """无进展熔断：连续重复相同失败签名或空转命中缓存，提前终止工具循环。"""


@dataclass
class BudgetPolicy:
    """单次运行预算。None 表示该项不设限。"""

    max_iterations: int | None = 3      # 工具循环轮数（与 SimpleAgent 默认一致）
    max_tool_calls: int | None = 12     # 单次运行工具调用总数（与 SimpleAgent 默认一致）
    max_no_progress: int | None = 2     # 连续无进展轮数上限（死循环熔断）
    max_elapsed_ms: int | None = None   # 运行总时长（预留，v2 接成本账单时启用）


@dataclass
class BudgetState:
    used_iterations: int = 0
    used_tool_calls: int = 0
    no_progress_rounds: int = 0
    last_failure_batch_sig: tuple[tuple[str, str, str], ...] | None = None
    records: list[ToolCallRecord] = field(default_factory=list)

    @property
    def exhausted_reason(self) -> str | None:
        return None  # 由 BudgetController 判定


class BudgetController:
    """持有 BudgetPolicy 并消费预算事件。"""

    def __init__(self, policy: BudgetPolicy | None = None):
        self.policy = policy or BudgetPolicy()
        self.state = BudgetState()

    def begin_iteration(self) -> None:
        """进入新一轮工具循环。触顶时留痕并抛出。"""
        self.state.used_iterations += 1
        limit = self.policy.max_iterations
        if limit is not None and self.state.used_iterations > limit:
            self.state.records.append(ToolCallRecord(
                tool="__budget__", ok=False, error_kind=f"exhausted:iterations>={limit}"))
            raise BudgetExceeded(
                f"工具循环轮数已达上限 {limit}（策略: iterations）")

    def can_afford(self, calls: int = 1) -> bool:
        """本批调用执行前的预检：超出工具调用上限时由调用方整批拒绝。"""
        limit = self.policy.max_tool_calls
        return limit is None or self.state.used_tool_calls + calls <= limit

    def charge(self, record: ToolCallRecord) -> None:
        """计入一次工具调用。触顶时留痕并抛出。"""
        self.state.used_tool_calls += 1
        self.state.records.append(record)
        limit = self.policy.max_tool_calls
        if limit is not None and self.state.used_tool_calls >= limit:
            # 恰好用满时不抛，超出上限才抛（保持原契约）
            pass
        if limit is not None and self.state.used_tool_calls > limit:
            self.state.records.append(ToolCallRecord(
                tool="__budget__", ok=False, error_kind=f"exhausted:tool_calls>={limit}"))
            raise BudgetExceeded(
                f"工具调用次数已达上限 {limit}（策略: tool_calls）")

    def record_round(
        self,
        batch_signatures: list[tuple[str, str, bool, str]],
        *,
        all_memo_hit: bool = False,
    ) -> None:
        """按整轮工具调用签名判定是否陷入无进展死循环（no_progress）。

        签名格式：(tool_name, params_hash, ok, error_kind)。
        触发条件：
        1. 本轮全部失败，且失败签名集合与上一轮完全一致；
        2. 或本轮全部命中本地 memo（没有任何新上游信息返回）。
        """
        if not batch_signatures:
            return
        limit = self.policy.max_no_progress
        if limit is None:
            return
        all_failed = all(not ok for _, _, ok, _ in batch_signatures)
        if all_failed:
            failure_sig = tuple(sorted((t, h, e) for t, h, ok, e in batch_signatures))
            if failure_sig == self.state.last_failure_batch_sig:
                self.state.no_progress_rounds += 1
            else:
                self.state.last_failure_batch_sig = failure_sig
                # 首次出现该失败签名计 1 次，下一轮若完全重复即触达 limit=2
                self.state.no_progress_rounds = 1
        elif all_memo_hit:
            self.state.no_progress_rounds += 1
            self.state.last_failure_batch_sig = None
        else:
            self.state.no_progress_rounds = 0
            self.state.last_failure_batch_sig = None

        if self.state.no_progress_rounds >= limit:
            self.state.records.append(ToolCallRecord(
                tool="__budget__",
                ok=False,
                error_kind=f"no_progress>={limit}",
            ))
            raise NoProgressExceeded(
                f"连续 {self.state.no_progress_rounds} 轮工具调用无进展（策略: no_progress），已提前熔断")

    @property
    def exhausted_reason(self) -> str | None:
        """预算是否已触顶（供终止判定展示原因，不抛异常）。"""
        limit = self.policy.max_iterations
        if limit is not None and self.state.used_iterations >= limit:
            return f"iterations={self.state.used_iterations}/{limit}"
        limit = self.policy.max_tool_calls
        if limit is not None and self.state.used_tool_calls >= limit:
            return f"tool_calls={self.state.used_tool_calls}/{limit}"
        return None
