"""ActVerifier：验证入口的门面（委托 TripQualityService）。

真实检查逻辑仍在 trip_quality_service（finalize/finalize_revision/
rebuild_schedule/calculate_budget），本模块提供稳定调用面 + Verdict 判定，
让规划/修订链路的验证步骤不再直接散落 import。
"""
from __future__ import annotations

from typing import Any

from .protocol import Verdict


class ActVerifier:
    """验证门面：持有一个 TripQualityService 实例。"""

    def __init__(self, quality_service: Any):
        self._quality = quality_service

    def finalize_plan(self, *args: Any, **kwargs: Any) -> Any:
        """规划收尾：重建时间轴并做质量检查（委托 finalize）。"""
        return self._quality.finalize(*args, **kwargs)

    def finalize_revision(self, *args: Any, **kwargs: Any) -> Any:
        """修订收尾（委托 finalize_revision）。"""
        return self._quality.finalize_revision(*args, **kwargs)

    def rebuild_schedule(self, *args: Any, **kwargs: Any) -> Any:
        """重建日程（委托 rebuild_schedule）。"""
        return self._quality.rebuild_schedule(*args, **kwargs)

    def calculate_budget(self, *args: Any, **kwargs: Any) -> Any:
        """预算重算（委托 calculate_budget）。"""
        return self._quality.calculate_budget(*args, **kwargs)

    def validate_plan(self, plan: Any, request: Any) -> list[str]:
        """交付校验统一入口（委托 trip_quality_service.validate）。

        P4 批2：validate/repair 拆成图上的条件边循环后，结构核对不再由
        图节点直接散落 import 质量服务；本方法是图节点做校验的唯一门面。
        """
        return self._quality.validate(plan, request)

    @staticmethod
    def needs_repair(plan: Any, request: Any) -> bool:
        """结构性修复判定（实现自 planner.needs_repair 上收到 harness，单一事实源）。

        仅对结构性失败重规划，避免为了轻微提醒重复消耗模型调用。
        planner.needs_repair 与本方法是同一实现的两层入口：Agent 兼容路径与
        测试替身继续走 planner 方法，图内非替身场景可直调本门面。
        """
        from datetime import datetime, timedelta

        start = datetime.strptime(request.start_date, "%Y-%m-%d").date()
        dates_are_valid = all(
            day.day_index == index
            and day.date == (start + timedelta(days=index)).isoformat()
            for index, day in enumerate(plan.days)
        )
        attraction_keys = [
            f"poi:{item.poi_id}" if item.poi_id else f"name:{''.join(item.name.lower().split())}"
            for day in plan.days for item in day.attractions
        ]
        minimum_attractions = 1  # 原 _minimum_attractions 各节奏下恒为 1
        return (
            plan.is_fallback
            or len(plan.days) != request.travel_days
            or not dates_are_valid
            or any(not day.attractions for day in plan.days)
            or any(len(day.attractions) < minimum_attractions for day in plan.days)
            or len(attraction_keys) != len(set(attraction_keys))
        )

    def verdict_from_warnings(self, warnings: list[str], *, kind: str = "quality") -> Verdict:
        """把质量服务返回的 warning 列表折算成 Verdict（全部视为通过+提示）。"""
        return Verdict(passed=True, kind=kind, warnings=list(warnings or []))
