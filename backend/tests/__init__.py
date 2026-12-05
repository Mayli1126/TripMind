"""后端测试包。

密闭性守卫：在导入任何 app 模块之前清空网络类密钥，保证测试不打真实服务。

背景（2026-12-04 worktree 二分定位）：.env 中的 AMAP_API_KEY / LLM_API_KEY /
BAIDU_* 在网络可达时会让部分测试（hotel_research 直连 AmapService、
stage_e/planning_retry 真实 LLM 路径家族等）产生非确定性失败——同一份代码
在"有密钥"与"无密钥"环境下失败集合完全不同（30 vs 8）。

本守卫强制测试运行在"未配置外部服务"的确定性状态；确需真实服务的测试
（目前没有）应显式 mock 或单独标记。
"""
import os

# 空字符串 = 服务层判定"未配置"，走离线/降级快路径
for _key in (
    "AMAP_API_KEY",
    "LLM_API_KEY",
    "BAIDU_SEARCH_API_KEY",
    "UNSPLASH_ACCESS_KEY",
    "UNSPLASH_SECRET_KEY",
):
    os.environ[_key] = ""

# 外部搜索服务整体关闭（连普通版一起）
os.environ["BAIDU_SEARCH_ENABLED"] = "false"
os.environ["BAIDU_SEARCH_STANDARD_ENABLED"] = "false"

# 测试默认关 Redis：需要 Redis 的测试自行显式开启并 mock/启动实例
os.environ.setdefault("REDIS_ENABLED", "false")

# 测试禁用本地向量模型（避免触发 90MB 模型下载）；向量相关测试用注入的假 embedder
os.environ["EMBEDDING_ENABLED"] = "false"

# 测试禁用规划查询缓存：缓存落 sqlite 会跨测试进程存活，命中后短路研究分支
# （曾导致 research_fanout 的天气分支被缓存跳过）。需要缓存语义的测试自行开启。
os.environ["PLAN_CACHE_ENABLED"] = "false"

# 测试禁用景点实拍图拉取（分享页会批量取图）：真正测取图逻辑的用例自行开启并 mock 图源
os.environ["ATTRACTION_IMAGE_ENABLED"] = "false"

# 默认关闭 LLM 用量计量：多数用例用假客户端（__new__ 构造），若落库会把假账
# 写进开发库，管理端账单页会混入测试噪声。计费相关用例自行置回 true。
os.environ["LLM_METER_ENABLED"] = "false"


def use_temp_db(testcase):
    """把 application_database 指到临时库并在测试结束销毁（防污染真实 dev DB）。"""
    from pathlib import Path as _Path
    from tempfile import TemporaryDirectory as _Temp
    from unittest import mock as _mock
    from app.infrastructure.database import application_database
    temp = _Temp()
    testcase.addCleanup(temp.cleanup)
    patcher = _mock.patch.object(application_database, "path",
                                 _Path(temp.name) / "test_memory.db")
    patcher.start()
    testcase.addCleanup(patcher.stop)
    from app.services import conversation_store, memory_store
    conversation_store.initialize()
    memory_store.initialize()
