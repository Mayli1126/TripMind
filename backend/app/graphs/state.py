"""PlanningGraph / RevisionGraph 状态定义（债 4：公共字段拆基类）。

原则：State 只存可序列化业务数据，不存客户端/回调/锁；
进度回调通过 RunnableConfig.configurable 传入，不进 State。

历史问题：两张图共用一份 PlanningState，"修改"专用的 6 个字段
（修改指令、基线版本、补丁、补丁错误……）常驻在规划状态里，
字段越加越乱，路由靠"这个字段空不空"判断，类型上完全不设防。
现在拆成三份：公共字段放 _PlanningBase 基类，两张图各自只声明专属字段。
LangGraph 用 get_type_hints(schema, include_extras=True) 读注解（合并继承链），
基类里的 Annotated reducer（merge_context / operator.add）两张图都拿得到。
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, Optional, TypedDict

from ..models.schemas import TripPlan, TripRequest

# PlanningState 持久化结构版本号：
# 任何增删/重命名跨节点字段或破坏性变更枚举语义时必须 +1，
# run_planning_graph 恢复断点时会校验此字段，防止发版前的存量断点静默跑歪。
PLANNING_STATE_SCHEMA_VERSION = 1


def merge_context(left: Optional[dict], right: Optional[dict]) -> dict:
    """context 字段级合并：并行节点各自写入自己的 key。"""
    merged: dict = dict(left or {})
    merged.update(right or {})
    return merged


class _PlanningBase(TypedDict, total=False):
    """两张图共用的字段：任务标识、请求输入、研究产物与最终结果。"""

    job_id: str
    request: TripRequest

    # research 阶段产物（未来拆成 4 个并行节点时用 reducer 合并）
    context: Annotated[dict, merge_context]
    warnings: Annotated[list[str], operator.add]

    plan: Optional[TripPlan]

    intercity_cost_per_person: int
    transportation_option: Any

    result: Optional[TripPlan]
    planning_feedback: dict                    # 服务端生成的冲突与冻结快照，不包含模型自动修复。
    error: Optional[str]


class PlanningState(_PlanningBase, total=False):
    """生成图专属字段：规划/修复循环与预算降级。

    修改图相关的字段已迁去 RevisionState，别在这里再加"修改"用的键。
    """

    schema_version: int
    planner_response: str
    replan_count: int
    max_repairs: int        # 交付段循环②的修复轮上限（run_planning_graph 建初值，默认 1）

    # 预算降级循环：budget_confirm 节点已执行的降级重生成次数
    budget_downgrade_attempts: int

    # ---- P4 批2：生成/交付两段条件边循环的中转状态 ----
    # skeleton_plan 失败原因（旧模式走 fallback_plan，researched 走 tourism_error）
    skeleton_error: Optional[str]
    # 骨架阶段的纯 JSON 中转（capacities/skeletons/overall，均为 model_dump 产物；
    # 刻意不存 pydantic 对象——RedisSaver 的 lc 包装陷阱只出现在业务模型跨节点往返时）
    skeleton_data: dict
    # plan_check 算出的结构判定旗标（循环①条件边读取，避免边函数重复判定）
    plan_needs_repair: bool
    # 交付段循环②：已执行的 repair_round 轮次与最近一轮校验发现
    # （plan_issues 用覆盖语义：修复后重校验应能清空，accumulate 会造成假阳性循环）
    repair_rounds: int
    plan_issues: list


class RevisionState(_PlanningBase, total=False):
    """修改图专属字段（此前错挂在 PlanningState 上，债 4）。

    - revision_instruction: 用户的自然语言修改要求；
    - base_version: 行程库当前版本号（乐观锁，None 不校验）；
    - plan_patch: PlanPatch（避免循环导入用 Any）；
    - patch_error / patched_plan / patch_issues: 解析与应用阶段产物。

    路由只在本图内部（route_after_parse / route_after_apply）依据
    plan_patch / patched_plan 是否为 None 判断；生成图从类型层面
    看不到这些字段，不会再出现"顺手读一下补丁字段"的隐性耦合。
    """

    revision_instruction: str
    base_version: Optional[int]               # 行程库当前版本号（乐观锁，None 不校验）
    plan_patch: Optional[Any]                 # PlanPatch（避免循环导入用 Any）
    regenerate_request: Optional[Any]         # 单日重排请求（regenerate_days 逃生舱，dict 结构）
    patch_error: Optional[str]
    patched_plan: Optional[TripPlan]
    patch_issues: list
