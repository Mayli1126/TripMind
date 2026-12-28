"""任务状态存储的内存/Redis 双实现（债 5）。

此前 PlanningJobService 的 get / events_since / cancel 各自内联一段
`if redis_enabled` 双轨逻辑，改一处逻辑很容易只改了一条分支，而这类
bug 只有切换运行模式才会暴露。现在两个模式的"读取/取消/运营快照"面
收敛成本文件的两个 Store 类，PlanningJobService 只在"选哪个 store"
这一处判模式（见 PlanningJobService._redis_store）。

范围说明：
- 写路径不在本文件：内存模式的执行/进度写在 PlanningJobService._run/_update，
  Redis 模式写在 RedisJobRecorder（planning_job_service.py），两者本就是
  独立的记录器，字段语义一致；
- 提交路径也不在这里：Redis 不可用时提交要直接 503 拒绝，与读取面的
  "回退内存"语义不同，留在 PlanningJobService._use_redis。
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from ..models.schemas import AgentExecutionState, PlanningJobResponse, PlanningMetrics, TripRequest
from .planning_metrics_service import project_metrics


def _now() -> datetime:
    return datetime.now(timezone.utc)


def build_job_event(
    progress: int,
    stage: str,
    message: str,
    status: str,
    agent: Optional[str] = None,
    agent_status: Optional[str] = None,
    duration_ms: Optional[int] = None,
) -> dict[str, Any]:
    """任务进度事件的统一形状，内存与 Redis 两个记录器共用。

    sequence 字段由记录器按各自机制覆盖：内存模式 = 列表长度（天然对齐），
    Redis 模式 = append_job_event 内部 INCR 生成的全局序号。
    """
    event: dict[str, Any] = {
        "sequence": 0,
        "progress": progress,
        "stage": stage,
        "message": message,
        "status": status,
        "timestamp": _now().isoformat(),
    }
    if agent:
        event["agent"] = agent
    if agent_status:
        event["agent_status"] = agent_status
    if duration_ms is not None:
        event["duration_ms"] = duration_ms
    return event


class MemoryJobStore:
    """内存模式的任务读取/取消面。

    任务字典仍归 PlanningJobService 所有（写路径在那边持锁更新），
    这里只封装读取与取消，构造时传入 service 引用即可。
    """

    def __init__(self, service) -> None:
        self._service = service

    def get(self, job_id: str) -> Optional[PlanningJobResponse]:
        with self._service._lock:
            job = self._service._jobs.get(job_id)
            if not job:
                return None  # 任务不在内存里；上层决定回退或抛 KeyError
            return PlanningJobResponse(
                job_id=job_id,
                trace_id=job_id, run_id=job.get('run_id', ''), diagnostics=job.get('diagnostics', {}),
                status=job["status"],
                progress=job["progress"],
                stage=job["stage"],
                message=job["message"],
                data=job["data"],
                error=job["error"],
                agents={
                    key: AgentExecutionState.model_validate(value)
                    for key, value in job["agents"].items()
                },
                metrics=PlanningMetrics.model_validate(project_metrics(
                    job["metrics"], job["created_at"], job["updated_at"], job["status"], job["agents"], _now(),
                )),
                created_at=job["created_at"].isoformat(),
                started_at=job["started_at"].isoformat() if job.get("started_at") else None,
                updated_at=job["updated_at"].isoformat(),
            )

    def events_since(self, job_id: str, sequence: int) -> Optional[list[dict[str, Any]]]:
        with self._service._lock:
            job = self._service._jobs.get(job_id)
            if not job:
                return None
            return [dict(event) for event in job["events"] if event["sequence"] >= sequence]

    def cancel(self, job_id: str) -> Optional[PlanningJobResponse]:
        with self._service._lock:
            job = self._service._jobs.get(job_id)
            if job is None:
                return None
            if job['status'] not in {'completed', 'failed', 'cancelled'}:
                job.update(status='cancelled' if job['status'] == 'queued' else 'cancelling', data=None,
                           stage='cancelled' if job['status'] == 'queued' else 'cancelling', message='已请求取消任务')
                self._service._append_event(job, job['progress'], job['stage'], job['message'], job['status'])
        return self.get(job_id)

    def snapshot(self) -> dict[str, Any]:
        """运营诊断用的状态分布（取代 operations_service 直接戳内部字段）。"""
        with self._service._lock:
            statuses: dict[str, int] = {}
            for job in self._service._jobs.values():
                statuses[job['status']] = statuses.get(job['status'], 0) + 1
            return dict(statuses=statuses, pending_executor_messages=self._service._pending)


class RedisJobStore:
    """Redis 模式的任务读取/取消面；字段语义与内存模式完全一致。

    "任务不在 Redis 里"一律返回 None，由 PlanningJobService 回退内存——
    这是迁移期/跨进程场景的既有行为（任务记录 24h 过期后，本进程内存
    里可能还留着刚结束的任务）。
    """

    def get(self, job_id: str) -> Optional[PlanningJobResponse]:
        from ..infrastructure import redis_client

        if redis_client.get_job_state(job_id):
            from .planning_job_service import RedisJobRecorder
            return RedisJobRecorder(job_id).response()
        return None

    def events_since(self, job_id: str, sequence: int) -> Optional[list[dict[str, Any]]]:
        from ..infrastructure import redis_client

        if redis_client.get_job_state(job_id):
            return redis_client.read_job_events(job_id, sequence)
        return None

    def cancel(self, job_id: str) -> Optional[PlanningJobResponse]:
        from ..infrastructure import redis_client
        from .job_state_machine import CANCELLABLE_STATES, JobStatus, TERMINAL_STATES

        state = redis_client.get_job_state(job_id)
        if not state:
            return None
        status = state.get('status')
        if status not in TERMINAL_STATES and status != JobStatus.CANCELLING.value:
            redis_client.transition_job(job_id, CANCELLABLE_STATES,
                                        status='cancelling', stage='cancelling', message='正在停止任务执行',
                                        waiting_input='', updated_at=_now().isoformat())
            if not redis_client._get_client().exists(f'trip:job:{job_id}:lease'):
                from .planning_job_service import RedisJobRecorder
                RedisJobRecorder(job_id).cancel()
        from .planning_job_service import RedisJobRecorder
        return RedisJobRecorder(job_id).response()

    def stored_request(self, job_id: str) -> TripRequest:
        """读取创建任务时保存的原始请求（resume 流程专用）。"""
        from ..infrastructure import redis_client

        state = redis_client.get_job_state(job_id)
        if not state or not state.get("request"):
            raise KeyError(job_id)
        return TripRequest.model_validate_json(state["request"], context={'from_storage': True})

    def mark_resumed(self, job_id: str) -> None:
        """用户已提交确认：清除 waiting_input 载荷，任务回到队列等 Worker 恢复。"""
        from ..infrastructure import redis_client
        from .job_state_machine import JobStatus, allowed_from

        redis_client.guarded_job_write(
            job_id, "", dict(waiting_input=None),
            allowed=allowed_from(JobStatus.QUEUED.value),
        )
        from .planning_job_service import RedisJobRecorder
        RedisJobRecorder(job_id).update(0, "queued", "已收到用户确认，任务重新入队", "queued")
