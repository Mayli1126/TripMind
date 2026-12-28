"""规划任务显式状态机（单一真相源）。

此前各状态写入点的 allowed 集合分散在 redis_client / planning_job_service /
job_store / planning_worker 多处，新增状态或排查非法迁移时容易遗漏。
本模块集中定义合法状态、终态集合与允许的迁移边，提供纯函数供所有写路径复用。
"""

from __future__ import annotations

from enum import Enum
from typing import Iterable, Optional


class JobStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_INPUT = "waiting_input"
    RETRYING = "retrying"
    CANCELLING = "cancelling"
    CANCELLED = "cancelled"
    COMPLETED = "completed"
    FAILED = "failed"


TERMINAL_STATES: frozenset[str] = frozenset({
    JobStatus.COMPLETED.value,
    JobStatus.FAILED.value,
    JobStatus.CANCELLED.value,
})

ACTIVE_STATES: frozenset[str] = frozenset({
    JobStatus.QUEUED.value,
    JobStatus.RUNNING.value,
    JobStatus.WAITING_INPUT.value,
    JobStatus.RETRYING.value,
    JobStatus.CANCELLING.value,
})

# 允许的状态迁移表：current_status -> frozenset[next_status]
# 包含同态自环（例如 running -> running 用于进度/诊断更新，queued -> queued 用于重复入队说明）。
# 终态出边强制为空，保证任何迟到写入都无法推翻终态。
TRANSITIONS: dict[str, frozenset[str]] = {
    JobStatus.QUEUED.value: frozenset({
        JobStatus.QUEUED.value,
        JobStatus.RUNNING.value,
        JobStatus.RETRYING.value,
        JobStatus.WAITING_INPUT.value,
        JobStatus.CANCELLING.value,
        JobStatus.CANCELLED.value,
        JobStatus.FAILED.value,
    }),
    JobStatus.RUNNING.value: frozenset({
        JobStatus.RUNNING.value,
        JobStatus.WAITING_INPUT.value,
        JobStatus.RETRYING.value,
        JobStatus.CANCELLING.value,
        JobStatus.CANCELLED.value,
        JobStatus.COMPLETED.value,
        JobStatus.FAILED.value,
    }),
    JobStatus.WAITING_INPUT.value: frozenset({
        JobStatus.QUEUED.value,
        JobStatus.WAITING_INPUT.value,
        JobStatus.CANCELLING.value,
        JobStatus.CANCELLED.value,
        JobStatus.FAILED.value,
    }),
    JobStatus.RETRYING.value: frozenset({
        JobStatus.QUEUED.value,
        JobStatus.RUNNING.value,
        JobStatus.RETRYING.value,
        JobStatus.CANCELLING.value,
        JobStatus.CANCELLED.value,
        JobStatus.FAILED.value,
    }),
    JobStatus.CANCELLING.value: frozenset({
        JobStatus.CANCELLING.value,
        JobStatus.CANCELLED.value,
    }),
    JobStatus.COMPLETED.value: frozenset(),
    JobStatus.FAILED.value: frozenset(),
    JobStatus.CANCELLED.value: frozenset(),
}

# 允许在"不改变 status"的前提下写任务附属字段的非终态集合
MUTABLE_STATES: frozenset[str] = ACTIVE_STATES

# 可接受用户取消请求的前置状态（排除已处于 cancelling 或终态）
CANCELLABLE_STATES: frozenset[str] = frozenset({
    JobStatus.QUEUED.value,
    JobStatus.RUNNING.value,
    JobStatus.RETRYING.value,
    JobStatus.WAITING_INPUT.value,
})

# 可写入诊断信息的状态（running / waiting_input）
DIAGNOSTIC_STATES: frozenset[str] = frozenset({
    JobStatus.RUNNING.value,
    JobStatus.WAITING_INPUT.value,
})

# 允许重试调度的活跃状态
RETRYABLE_STATES: frozenset[str] = frozenset({
    JobStatus.RUNNING.value,
    JobStatus.RETRYING.value,
})


def is_terminal(status: Optional[str]) -> bool:
    return bool(status) and status in TERMINAL_STATES


def can_transition(current: Optional[str], target: str) -> bool:
    """判定 current -> target 是否为合法状态迁移。"""
    if not current or current not in TRANSITIONS:
        return False
    return target in TRANSITIONS[current]


def allowed_from(target: str) -> set[str]:
    """反查允许迁移到 target 的所有前置状态集合。"""
    return {
        src for src, targets in TRANSITIONS.items()
        if target in targets
    }


def validate_states_subset(states: Iterable[str]) -> bool:
    return all(s in TRANSITIONS for s in states)
