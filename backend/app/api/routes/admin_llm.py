"""管理员成本账单（2.1）：LLM 用量与花费，仅后台可见。

边界（必须守住）：
- 挂 `/api/admin/llm`，中间件已拦非管理员，路由内再显式校验一次；
- 不向普通用户暴露任何用量/花费字段，前端也不在用户侧展示；
- 金额是**估算账单**，用于决策参考，不是财务对账凭证。
"""

from fastapi import APIRouter, HTTPException, Request

from ...infrastructure import llm_meter
from ..auth import current_user

router = APIRouter(prefix="/admin/llm", tags=["管理员"])


def _require_admin(request: Request) -> None:
    if current_user(request)["role"] != "admin":
        raise HTTPException(403, "需要管理员权限")


@router.get("/usage")
def usage(request: Request, days: int = 7):
    _require_admin(request)
    summary = llm_meter.store().summary(days=days)
    summary["pricing"] = llm_meter.pricing_view()
    summary["budget"] = llm_meter.budget_status()
    return summary


@router.get("/usage/recent")
def usage_recent(request: Request, limit: int = 50):
    _require_admin(request)
    return {"items": llm_meter.store().recent(limit=limit)}


@router.get("/budget")
def budget(request: Request):
    _require_admin(request)
    return {**llm_meter.budget_status(), "pricing": llm_meter.pricing_view()}
