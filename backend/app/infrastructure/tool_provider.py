"""统一工具提供方契约 + 工具健康度聚合。

现状是"鸭子类型碰巧对齐"：MCP 走 MCPToolAdapter（stdio 会话池），高德 REST 与
联网研究走 LocalToolAdapter（本地函数），两者都靠 expanded_tools/call_expanded
被 SimpleAgent 接受，却没有任何一处声明它们是同一种东西，健康状况也只散落在
task_trace 事件里（连续失败摘除工具的那条事件甚至因为字段白名单丢掉了工具名）。

这里把契约显式化：
- ToolProvider 协议：name / kind / expanded_tools / call_expanded；
- provider_kind()：给尚未标注 kind 的旧适配器与测试替身推断传输类型；
- ToolHealthRegistry：按工具聚合调用结果，供管理端诊断读取。

刻意不做的事：不改任何调用语义（并行、自愈、错误分级都留在 SimpleAgent），
不做 Prometheus/OTel 指标（2.2 已裁决不做），不缓存工具结果。
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Optional, Protocol, runtime_checkable

# 聚合表上限：工具名来自提供方清单，理论上几十个；设上限只为防止异常名字把内存吃光。
_MAX_TRACKED_TOOLS = 200
# 与 SimpleAgent 的自愈阈值一致：连续失败到这个次数就本轮摘除。
QUARANTINE_STREAK = 3


@runtime_checkable
class ToolProvider(Protocol):
    """工具提供方：一次挂载一批只读子工具，按展开名执行。"""

    name: str
    kind: str  # mcp / rest / model … 传输类型，只用于诊断展示

    def expanded_tools(self) -> list[dict[str, Any]]:
        """返回子工具描述：{name, description, schema, read_only}。"""

    def call_expanded(self, expanded_name: str, arguments: dict[str, Any]) -> str:
        """执行一个子工具；失败必须抛异常，不得返回"看起来成功"的空结果。"""


def provider_kind(provider: Any) -> str:
    """读取提供方类型；未显式标注时按特征推断（兼容旧适配器与测试替身）。"""
    kind = getattr(provider, "kind", None)
    if isinstance(kind, str) and kind:
        return kind
    manager = getattr(provider, "manager", None)
    if manager is not None:
        # 延迟导入：mcp_client 依赖本模块之外的会话管理，反向导入会成环。
        from .mcp_client import MCPClientManager

        if isinstance(manager, MCPClientManager):
            return "mcp"
    return "rest"


def provider_name(provider: Any) -> str:
    name = getattr(provider, "name", None)
    return name if isinstance(name, str) and name else type(provider).__name__


class ToolHealthRegistry:
    """按工具聚合调用结果（进程内、只增计数），供管理端诊断读取。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tools: dict[str, dict[str, Any]] = {}

    def _entry(self, tool: str, provider: str, kind: str) -> Optional[dict[str, Any]]:
        entry = self._tools.get(tool)
        if entry is None:
            if len(self._tools) >= _MAX_TRACKED_TOOLS:
                return None
            entry = self._tools[tool] = {
                "tool": tool, "provider": provider, "kind": kind,
                "calls": 0, "ok": 0, "failed": 0,
                "consecutive_failures": 0, "quarantines": 0,
                "last_error_type": None, "last_called_at": None,
            }
        return entry

    def record(self, tool: str, *, provider: str, kind: str, ok: bool,
               error_type: Optional[str] = None) -> None:
        with self._lock:
            entry = self._entry(tool, provider, kind)
            if entry is None:
                return
            entry["calls"] += 1
            entry["ok" if ok else "failed"] += 1
            entry["consecutive_failures"] = 0 if ok else entry["consecutive_failures"] + 1
            if not ok and error_type:
                entry["last_error_type"] = error_type
            entry["last_called_at"] = datetime.now(timezone.utc).isoformat()

    def quarantine(self, tool: str, *, provider: str, kind: str) -> None:
        """记录一次"连续失败被本轮摘除"。

        本轮备忘命中的失败不会打上游，因此 calls/failed 可能小于模型实际看到的
        失败次数；摘除是执行器已经做出的决定，这里把连败计数补到阈值，
        保证诊断里的 quarantined 与执行器行为一致。
        """
        with self._lock:
            entry = self._entry(tool, provider, kind)
            if entry is None:
                return
            entry["quarantines"] += 1
            entry["consecutive_failures"] = max(entry["consecutive_failures"], QUARANTINE_STREAK)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            tools = [dict(entry) for entry in self._tools.values()]
        for entry in tools:
            entry["quarantined"] = entry["consecutive_failures"] >= QUARANTINE_STREAK
        tools.sort(key=lambda item: (-item["calls"], item["tool"]))
        return {
            "scope": "current_process_since_start",
            "quarantine_streak": QUARANTINE_STREAK,
            "tracked": len(tools),
            "unhealthy": [entry["tool"] for entry in tools if entry["quarantined"]],
            "tools": tools,
        }

    def reset_for_tests(self) -> None:
        with self._lock:
            self._tools.clear()


tool_health = ToolHealthRegistry()
