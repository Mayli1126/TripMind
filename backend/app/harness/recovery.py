"""RecoveryPolicy：失败恢复策略与调度。

现状：修复轮（planning_repair_service）、降级（fallback_plan_service）、
修订原子回滚（revision_graph）各自为政。本模块把策略显式化：按失败类别给出
恢复链，并提供 dispatch 按链顺序执行——动作不可采用时进入下一步，异常照常上抛
（是否兜底由调用方的外层异常处理决定）。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Optional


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
    """按失败类型给出恢复路径，并按链顺序调度。"""

    # 与现有行为一一对应的默认路径（顺序即优先级）
    DEFAULT_CHAIN: tuple[RecoveryStep, ...] = (
        RecoveryStep(RecoveryAction.REPAIR, "结构校验失败或硬冲突（钟点矛盾/闭馆撞车）"),
        RecoveryStep(RecoveryAction.ROLLBACK, "修订执行失败——原计划保持不变"),
        RecoveryStep(RecoveryAction.CLARIFY, "指令无法解析为可执行操作"),
        RecoveryStep(RecoveryAction.DEGRADE, "联网/上游数据不可用，改用缓存或模板"),
        RecoveryStep(RecoveryAction.ABORT, "以上全部不可行"),
    )

    # 按失败类别的专用链：只保留该场景下真正可用的动作。
    CHAINS: dict[str, tuple[RecoveryStep, ...]] = {
        # 规划结果结构不合格：先受限修复一次，再降级为参考计划。
        "structure": (
            RecoveryStep(RecoveryAction.REPAIR, "结构校验失败或硬冲突，先做一次受限修复"),
            RecoveryStep(RecoveryAction.DEGRADE, "修复不可采用，改用模板参考计划"),
            RecoveryStep(RecoveryAction.ABORT, "降级也不可用"),
        ),
        # 修订执行失败：原计划必须保持不变，不做修复轮。
        "revision_execute": (
            RecoveryStep(RecoveryAction.ROLLBACK, "修订执行失败——原计划保持不变"),
            RecoveryStep(RecoveryAction.CLARIFY, "指令无法解析为可执行操作"),
            RecoveryStep(RecoveryAction.ABORT, "回滚与澄清都不可行"),
        ),
        # 修订解析不确定：只能追问，不能猜。
        "revision_parse": (
            RecoveryStep(RecoveryAction.CLARIFY, "指令有歧义或无法唯一定位"),
            RecoveryStep(RecoveryAction.ABORT, "无法澄清"),
        ),
        # 上游/联网不可用：直接降级，且必须向用户明示。
        "upstream": (
            RecoveryStep(RecoveryAction.DEGRADE, "联网/上游数据不可用，改用缓存或模板"),
            RecoveryStep(RecoveryAction.ABORT, "降级也不可用"),
        ),
        # P4 批2（生成段条件边循环①）：结构判定失败先修一轮；
        # 预算用尽不追加修复——按现网语义"带着当前结果继续走收尾"，
        # 属静默放行（user_visible=False 区分于交付段的降级警告）。
        "plan_structure": (
            RecoveryStep(RecoveryAction.REPAIR, "needs_repair 结构判定失败且修复预算可用"),
            RecoveryStep(RecoveryAction.DEGRADE, "预算用尽：不再修，带当前结果进入收尾", user_visible=False),
        ),
        # P4 批2（交付段条件边循环②）：核验反馈有硬冲突/密度不足先修；
        # 超限后带警告交付（与"空天仍交付"的现网语义一致）。
        # 注：researched 模式下"编造/越池"类失败不走本链——enforce_researched_plan
        # 直接抛 TourismResearchError（ABORT 语义），那是异常通道而非路由决策。
        "plan_delivery": (
            RecoveryStep(RecoveryAction.REPAIR, "交付校验发现硬冲突/空天且修复轮次可用"),
            RecoveryStep(RecoveryAction.DEGRADE, "轮次用尽：带警告交付（空天保留说明）"),
        ),
    }

    def chain_for(self, failure_kind: str) -> tuple[RecoveryStep, ...]:
        """按失败类别返回候选恢复链；未登记的类别返回默认链。"""
        return self.CHAINS.get(failure_kind, self.DEFAULT_CHAIN)

    def first_action(self, failure_kind: str) -> RecoveryStep:
        return self.chain_for(failure_kind)[0]

    def decide_repair(self, failure_kind: str, attempts: int,
                      *, max_rounds: int = 1) -> RecoveryAction:
        """条件边循环的恢复决策：预算内→REPAIR；用尽→按链取下一动作。

        图的条件边只调用本方法并把返回的动作映射为路由，不在节点内
        散落"修不修、何时停"的策略判断——策略归 harness，图只做编排。
        链首不是 REPAIR（如上游降级类）时直接返回链首动作，不受轮次影响。
        """
        chain = self.chain_for(failure_kind)
        if not chain:
            return RecoveryAction.ABORT
        head = chain[0]
        if head.action != RecoveryAction.REPAIR:
            return head.action
        if attempts < max_rounds:
            return RecoveryAction.REPAIR
        # 预算用尽：走链上的后续动作（DEGRADE/ABORT），链里只登记了 REPAIR 时兜底 ABORT。
        return chain[1].action if len(chain) > 1 else RecoveryAction.ABORT

    def dispatch(self, failure_kind: str,
                 executors: dict[RecoveryAction, Callable[[], Any]],
                 *, accept: Optional[Callable[[Any], bool]] = None,
                 ) -> tuple[Optional[RecoveryStep], Any]:
        """按恢复链顺序执行；返回 (采用的步骤, 结果)，全部不可采用时返回 (None, None)。

        executors 里没有登记的动作直接跳过；accept 返回 False 表示该动作的结果
        不可采用，继续走下一步。执行器抛出的异常照常上抛，不在这里吞掉。
        """
        for step in self.chain_for(failure_kind):
            executor = executors.get(step.action)
            if executor is None:
                continue
            result = executor()
            if accept is not None and not accept(result):
                continue
            return step, result
        return None, None

    @staticmethod
    def wrap(step: RecoveryStep, executor: Callable[[], object]) -> object:
        """执行一个恢复步骤的最小包装（保留异常语义）。"""
        return executor()
