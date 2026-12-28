"""Tool 层幂等键与结果存储契约（Agent Harness）。

设计动机：SimpleAgent 原有的 memo 仅存活于单次 run() 的内存中；
任务崩溃重试、Worker 接管或节点重入时，内存 memo 已丢失，会重复调用高成本工具。
本模块提供：
- 确定性幂等键生成（Runtime 侧计算，绝不交给 LLM 捏造）；
- 轻量 ToolResultStore Protocol + 内存实现（线程安全、支持 TTL）；
- 回调适配器 CallbackToolResultStore（由上层注入 Redis 等外部存储，保持
  harness 不反向依赖 infrastructure 的分层纪律）。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
from typing import Any, Callable, Optional, Protocol

DEFAULT_SUCCESS_TTL = 3600
DEFAULT_NEGATIVE_TTL = 60


def normalize_params(params: Any) -> str:
    """将工具参数序列化为确定性规范 JSON 字符串。"""
    return json.dumps(params, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)


def make_tool_idempotency_key(scope: str, tool_name: str, params: Any) -> str:
    """生成由 Runtime 决定的工具幂等键：tool_idem:{scope}:{sha256[:24]}。"""
    canonical = f"{tool_name}\n{normalize_params(params)}"
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    clean_scope = (scope or "default").strip().replace(" ", "_")
    return f"tool_idem:{clean_scope}:{digest}"


class ToolResultStore(Protocol):
    """工具幂等结果存储协议。返回 (serialized_result, ok) 或 None。"""

    def get(self, key: str) -> Optional[tuple[str, bool]]: ...

    def set(self, key: str, content: str, ok: bool, *, ttl_seconds: int = DEFAULT_SUCCESS_TTL) -> None: ...


class MemoryToolResultStore:
    """线程安全的进程内幂等结果缓存（单机模式与单元测试默认实现）。"""

    def __init__(self, *, max_entries: int = 1024) -> None:
        self._lock = threading.Lock()
        self._max_entries = max(1, max_entries)
        self._data: dict[str, tuple[float, str, bool]] = {}

    def get(self, key: str) -> Optional[tuple[str, bool]]:
        now = time.monotonic()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            expires_at, content, ok = entry
            if expires_at <= now:
                self._data.pop(key, None)
                return None
            return content, ok

    def set(self, key: str, content: str, ok: bool, *, ttl_seconds: int = DEFAULT_SUCCESS_TTL) -> None:
        if ttl_seconds <= 0:
            return
        expires_at = time.monotonic() + ttl_seconds
        with self._lock:
            if len(self._data) >= self._max_entries and key not in self._data:
                # 简单按最早写入淘汰，防止长进程内存无界增长
                oldest = next(iter(self._data))
                self._data.pop(oldest, None)
            self._data[key] = (expires_at, content, ok)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


class CallbackToolResultStore:
    """通用回调适配器：由上层注入 Redis cache_get/cache_set 等存储函数。"""

    def __init__(
        self,
        getter: Callable[[str], Optional[str]],
        setter: Callable[[str, str, int], None],
    ) -> None:
        self._getter = getter
        self._setter = setter

    def get(self, key: str) -> Optional[tuple[str, bool]]:
        raw = self._getter(key)
        if not raw:
            return None
        try:
            payload = json.loads(raw)
            content = payload["content"]
            ok = bool(payload["ok"])
            if not isinstance(content, str):
                return None
            return content, ok
        except (ValueError, KeyError, TypeError):
            return None

    def set(self, key: str, content: str, ok: bool, *, ttl_seconds: int = DEFAULT_SUCCESS_TTL) -> None:
        if ttl_seconds <= 0:
            return
        raw = json.dumps({"content": content, "ok": bool(ok)}, ensure_ascii=False)
        self._setter(key, raw, ttl_seconds)
