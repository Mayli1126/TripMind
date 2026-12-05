"""LLM服务模块

LLM 客户端实现已迁移至 app/infrastructure/llm_client.py（原生 OpenAI SDK），
本模块只保留工厂与单例入口，供既有调用方无缝使用。
"""

import os
import threading

from ..infrastructure.applog import get_logger
from ..infrastructure.llm_client import LLMClient

logger = get_logger(__name__)

# 延迟初始化，确保 .env 已加载。
_llm_instance: LLMClient | None = None
# 按用途的实例缓存（只用于成本分账，配置一致）。
_purpose_instances: dict[str, LLMClient] = {}
_purpose_lock = threading.Lock()


def create_llm(purpose: str | None = None) -> LLMClient:
    """创建独立 LLM 客户端，供并行 Agent 隔离会话与客户端状态。

    purpose 只影响成本账单的「按功能分账」，不影响调用行为。
    """
    # temperature 固定 1.0：阿里云 MaaS 端点只允许 temperature=1；
    # 代理探测/直连流式回退逻辑在 LLMClient 内部实现。
    return LLMClient(
        temperature=1.0,
        max_tokens=int(os.getenv("LLM_MAX_TOKENS", "8192")),
        purpose=purpose,
    )


def get_llm(purpose: str | None = None) -> LLMClient:
    """获取LLM实例(单例模式)

    purpose 非空时按用途各建一个实例（仅多一个对象，配置完全相同），
    这样"回退主模型"的模块也能在账单里区分开。
    """
    global _llm_instance

    if purpose:
        with _purpose_lock:
            instance = _purpose_instances.get(purpose)
            if instance is None:
                instance = create_llm(purpose)
                _purpose_instances[purpose] = instance
            return instance

    if _llm_instance is None:
        _llm_instance = create_llm()
        logger.info("LLM服务初始化成功")
        logger.info(f"   模型: {_llm_instance.model}")
        logger.info(f"   最大输出: {_llm_instance.max_tokens} tokens")

    return _llm_instance
