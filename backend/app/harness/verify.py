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

    def verdict_from_warnings(self, warnings: list[str], *, kind: str = "quality") -> Verdict:
        """把质量服务返回的 warning 列表折算成 Verdict（全部视为通过+提示）。"""
        return Verdict(passed=True, kind=kind, warnings=list(warnings or []))
