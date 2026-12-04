"""RecoveryPolicy：失败恢复策略的显式描述（阶段一）。

现状：修复轮（planning_repair_service）、降级（fallback_plan_service）、
修订原子回滚（revision_graph）各自为政。本模块先把策略**描述**出来，
让恢复路径可枚举、可测试；真正的统一调度在阶段二之后按需收编。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Callable


class RecoveryAction(str, Enum):
    """可恢复动作的统一词汇表。"""

    REPAIR = "repair"            # 受限修复轮（硬冲突/内容密度不足）
    ROLLBACK = "rollback"        # 原子回滚到原计划（修订失败时）
    DEGRADE = "degrade"          # 降级：无核验数据/模板计划/缓存兜底
    CLARIFY = "clarify"          # 转向澄清提问（修订解析不确定时）
    ABORT = "abort"              # 终止并把可展示原因带给用户


@dataclass(frozen=True)
class RecoveryStep:
    """一条恢复路径：动作 + 触发条件描述 + 是否保留用户可见痕迹。"""

    action: RecoveryAction
    trigger: str                                  # 人类可读触发条件
    user_visible: bool = True                     # 降级是否需要向用户明示


class RecoveryPolicy:
    """按失败类型给出恢复路径。阶段一为声明式查表，不含执行逻辑。"""

    # 与现有行为一一对应的默认路径（顺序即优先级）
    DEFAULT_CHAIN: tuple[RecoveryStep, ...] = (
        RecoveryStep(RecoveryAction.REPAIR, "结构校验失败或硬冲突（钟点矛盾/闭馆撞车）"),
        RecoveryStep(RecoveryAction.ROLLBACK, "修订执行失败——原计划保持不变"),
        RecoveryStep(RecoveryAction.CLARIFY, "指令无法解析为可执行操作"),
        RecoveryStep(RecoveryAction.DEGRADE, "联网/上游数据不可用，改用缓存或模板"),
        RecoveryStep(RecoveryAction.ABORT, "以上全部不可行"),
    )

    def chain_for(self, failure_kind: str) -> tuple[RecoveryStep, ...]:
        """按失败类别返回候选恢复链（阶段一：全部返回默认链）。"""
        return self.DEFAULT_CHAIN

    def first_action(self, failure_kind: str) -> RecoveryStep:
        return self.chain_for(failure_kind)[0]

    @staticmethod
    def wrap(step: RecoveryStep, executor: Callable[[], object]) -> object:
        """执行一个恢复步骤的最小包装（保留异常语义）。"""
        return executor()
