"""统一运行日志入口（债 9：全项目 136 处 print 改造）。

print 没有级别、没有 trace_id，生产排障只能去日志里 grep 关键字；
全项目运行日志统一走 get_logger()。约定：
- info    = 生命周期/结果摘要（启动步骤、任务完成摘要）；
- debug   = 逐请求/逐调用的细节（默认不输出，调高级别后才打印）；
- warning = 降级、重试、配置异常等值得注意但不致命的事；
- error   = 异常与失败。

trace_id 由 TraceFilter 从 task_trace.request_id 上下文变量注入：
任务执行器会 activate 任务编号，HTTP 请求路径由中间件设置；
两者都没有时显示 "-"。

为什么不读 config.get_settings().log_level：config.py 自己也要打日志，
本模块若反向依赖 config 会造成导入环；直接读环境变量 LOG_LEVEL，
config.Settings.log_level 与它同源（.env 注入）。
stderr 默认自带 backslashreplace 错误处理，Windows GBK 控制台写
中文/特殊字符不会抛 UnicodeEncodeError——这正是旧 _safe_print 想解决的。
"""
from __future__ import annotations

import logging
import os
import sys

_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()


def get_logger(name: str) -> logging.Logger:
    """取 'tripmind.' 命名空间下的模块 logger；传 __name__ 即可。"""
    return logging.getLogger(f"tripmind.{name}")


class TraceFilter(logging.Filter):
    """给每条日志注入 trace_id 上下文，替代 print 时代"靠猜哪条是谁的"。"""

    def filter(self, record: logging.LogRecord) -> bool:
        from .task_trace import request_id  # 函数内导入避免模块环

        record.trace_id = request_id.get() or "-"
        return True


def configure() -> None:
    """配置 'tripmind' 根 logger（幂等，可重复调用）。"""
    root = logging.getLogger("tripmind")
    if any(isinstance(h, logging.StreamHandler) for h in root.handlers):
        return
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s trace=%(trace_id)s %(message)s",
        datefmt="%H:%M:%S",
    ))
    handler.addFilter(TraceFilter())
    root.addHandler(handler)
    root.setLevel(_LEVEL)
    root.propagate = False


# 模块被首次导入即完成基础配置：config.py 等启动早期日志也能落到 stderr。
configure()
