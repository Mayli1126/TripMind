"""本地 BGE 向量化服务：fastembed 承载 bge-small-zh-v1.5（可选依赖）。

设计：进程内懒加载（首次 embed 时才初始化模型），可用性检测零副作用
（不下载不加载——只在真正调用时才拉模型）。任何失败静默降级，
调用方拿到 None 即回退纯关键词召回，绝不阻断主链路。

开关：EMBEDDING_ENABLED=false 强制停用（测试密闭守卫用）；
缺省 auto：装了 fastembed 就用。
"""
from __future__ import annotations

import logging
import math
import os
import threading

logger = logging.getLogger("tripmind.memory_embedding")

MODEL_NAME = os.getenv("EMBEDDING_MODEL", "BAAI/bge-small-zh-v1.5")
_CACHE_DIR = os.getenv("EMBEDDING_CACHE_DIR") or None  # 缺省走 fastembed 本地缓存

_model = None
_model_lock = threading.Lock()
_load_failed = False


def _disabled() -> bool:
    return os.getenv("EMBEDDING_ENABLED", "auto").strip().lower() == "false"


def available() -> bool:
    """可用性检测：开关未关 + fastembed 可导入。零副作用，不触发模型下载。"""
    if _disabled() or _load_failed:
        return False
    try:
        import fastembed  # noqa: F401
        return True
    except ImportError:
        return False


def _get_model():
    """懒加载模型；失败永久标记，避免反复尝试。"""
    global _model, _load_failed
    if _model is None and not _load_failed:
        with _model_lock:
            if _model is None and not _load_failed:
                try:
                    from fastembed import TextEmbedding
                    _model = TextEmbedding(model_name=MODEL_NAME, cache_dir=_CACHE_DIR)
                    logger.info("本地向量模型已加载：%s", MODEL_NAME)
                except Exception as exc:
                    logger.info("向量模型加载失败，降级关键词召回：%s", type(exc).__name__)
                    _load_failed = True
    return _model


def embed(text: str) -> list[float] | None:
    """单条文本 → 归一化向量；不可用或失败返回 None。"""
    vectors = embed_many([text])
    return vectors[0] if vectors else None


def embed_many(texts: list[str]) -> list[list[float]] | None:
    """批量向量化；不可用或失败返回 None（调用方降级）。"""
    if not texts or _disabled():
        return None
    model = _get_model()
    if model is None:
        return None
    try:
        return [vec.tolist() for vec in model.embed(texts)]
    except Exception:
        logger.exception("向量化失败（已静默）")
        return None


def cosine(a: list[float], b: list[float]) -> float:
    """余弦相似度；bge 输出已归一化，此实现仍做完整计算以兼容任意向量。"""
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    norm_a = math.sqrt(sum(x * x for x in a))
    norm_b = math.sqrt(sum(y * y for y in b))
    if not norm_a or not norm_b:
        return 0.0
    return dot / (norm_a * norm_b)
