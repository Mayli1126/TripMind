"""原生 OpenAI SDK LLM 客户端（替代 HelloAgentsLLM）。

保留原 llm_service 已验证的行为：
- 从 LLM_* 环境变量读取配置；
- qwen 端点 temperature=1 约束；
- 探测客户端 max_retries=0（60s 超时立即切直连，不被 SDK 静默重试拖成 3 倍）；
- 直连强制不走系统代理，并用流式收集完整回复（读超时只作用于 chunk 间隔）；
- 代理被探测为不可用后全局直连，不再重复探测。
"""

from __future__ import annotations

import os
import threading
import time
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlparse

import httpx
from openai import APIConnectionError, APITimeoutError, BadRequestError, OpenAI

from . import llm_meter

_RETRYABLE_CAUSES = (APITimeoutError, APIConnectionError)

# 代理损坏标志：进程内共享（模块级 Event），所有 LLMClient 实例统一读写。
# 一旦某次可重试异常确认"对当前 base_url 实际生效的代理"（env 或 Windows 注册表，
# 与 httpx 同源）把请求卡住，后续调用直接走直连，不再逐个实例重复探测。
_PROXY_BROKEN = threading.Event()


def reset_proxy_broken() -> None:
    """测试隔离用：显式清除进程内共享标志。__init__/shutdown 不再隐式清它。"""
    _PROXY_BROKEN.clear()


def _has_effective_proxy(url: str) -> bool:
    """判定"对 url 当前是否真的会走代理"，与 httpx 行为对齐（httpx 也用 getproxies，含 Windows 注册表）。
    host 为空、被 NO_PROXY 覆盖、或 getproxies/proxy_bypass 抛任何异常，一律按"无生效代理"返回 False，
    绝不吞掉或替换原始 LLM 异常。"""
    try:
        parsed = urlparse(url)
        host = parsed.hostname
        if not host or urllib.request.proxy_bypass(host):
            return False
        scheme = parsed.scheme or "https"
        proxies = urllib.request.getproxies()
        return bool(proxies.get(scheme) or proxies.get("all"))
    except Exception:
        return False


def _is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, _RETRYABLE_CAUSES):
        return True
    text = str(exc).lower()
    return any(key in text for key in ("timeout", "timed out", "read timeout", "connect", "connection"))


@dataclass
class LLMResult:
    content: str
    raw: Any = field(default=None, repr=False)
    tool_calls: list[dict] = field(default_factory=list)
    finish_reason: Optional[str] = None
    reasoning_content: Optional[str] = field(default=None, repr=False)


class LLMClient:
    """OpenAI 兼容端点的同步客户端，带“代理超时后切直连”回退。"""

    # 计量归属与模型名给类级默认值：测试会用 __new__ 绕过 __init__ 构造最小客户端。
    model: str = ""
    purpose: Optional[str] = None

    def __init__(
        self,
        model: Optional[str] = None,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        temperature: float = 1.0,
        max_tokens: Optional[int] = None,
        timeout: Optional[int] = None,
        purpose: Optional[str] = None,
    ) -> None:
        self.model = model or os.getenv("LLM_MODEL_ID", "")
        # 计量归属（2.1）：客户端自带的模块用途优先于任务上下文，用于按功能分账。
        self.purpose = purpose
        self.api_key = api_key or os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY", "")
        self.base_url = (
            base_url
            or os.getenv("LLM_BASE_URL")
            or "https://dashscope.aliyuncs.com/compatible-mode/v1"
        )
        # 阿里云 MaaS 端点只允许 temperature=1。
        self.temperature = temperature
        self.max_tokens = max_tokens if max_tokens is not None else int(os.getenv("LLM_MAX_TOKENS", "8192"))
        full_timeout = int(timeout if timeout is not None else os.getenv("LLM_TIMEOUT", "180"))
        self.timeout = full_timeout
        probe_timeout = min(full_timeout, 60)

        # 探测客户端：跟随系统代理；max_retries=0，超时立即抛给回退逻辑。
        self._client = OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            timeout=probe_timeout,
            max_retries=0,
        )

        self.provider = "custom"
        self._direct_client: Optional[OpenAI] = None
        self._direct_lock = threading.Lock()
        # 不在这里初始化 _proxy_broken：它是进程内共享标志（见 _PROXY_BROKEN），
        # 在 __init__ 里赋值会把别的实例已判定的"代理已坏"错误清零。

    # ------------------------------------------------------------------
    def _make_direct_client(self) -> OpenAI:
        """强制直连（忽略代理环境变量），流式收集大响应。"""
        http = httpx.Client(
            transport=httpx.HTTPTransport(proxy=None, retries=0),
            timeout=httpx.Timeout(self.timeout, connect=30, pool=30),
        )
        return OpenAI(
            api_key=self.api_key,
            base_url=self.base_url,
            http_client=http,
            timeout=self.timeout,
            max_retries=0,
        )

    def _get_direct_client(self) -> OpenAI:
        with self._direct_lock:
            if self._direct_client is None:
                self._direct_client = self._make_direct_client()
            return self._direct_client

    @property
    def _proxy_broken(self) -> bool:
        """进程内共享的代理损坏标志（读写兼容既有"按实例属性用 _proxy_broken"的调用与测试）。"""
        return _PROXY_BROKEN.is_set()

    @_proxy_broken.setter
    def _proxy_broken(self, value: bool) -> None:
        if value:
            _PROXY_BROKEN.set()
        else:
            _PROXY_BROKEN.clear()

    @staticmethod
    def _usage_numbers(usage: Any) -> tuple[int, int, int]:
        """从 usage 对象取 (prompt, completion, cached)；上游缺失时返回全 0。"""
        if not usage:
            return 0, 0, 0
        prompt = int(getattr(usage, "prompt_tokens", 0) or 0)
        completion = int(getattr(usage, "completion_tokens", 0) or 0)
        details = getattr(usage, "prompt_tokens_details", None)
        cached = int(getattr(details, "cached_tokens", 0) or 0) if details else 0
        return prompt, completion, cached

    def _meter(self, *, started: float, messages: Any, usage: Any = None,
               content: str = "", stream: bool = False, ok: bool = True,
               error_type: Optional[str] = None) -> None:
        """一次调用一行账；上游没给 usage 时按字符估算并标记 estimated。"""
        prompt, completion, cached = self._usage_numbers(usage)
        estimated = False
        if ok and not usage:
            prompt = llm_meter.estimate_prompt_tokens(messages)
            completion = llm_meter.estimate_tokens(content)
            estimated = True
        llm_meter.record(
            model=self.model, purpose=self.purpose,
            prompt_tokens=prompt, completion_tokens=completion, cached_tokens=cached,
            estimated=estimated, latency_ms=int((time.perf_counter() - started) * 1000),
            ok=ok, error_type=error_type, stream=stream,
        )

    def _direct_complete(self, messages: list[dict], **kwargs: Any) -> LLMResult:
        from .provider_guard import provider_guard
        with provider_guard.slot('llm', self.api_key, self.base_url):
            return self._direct_complete_guarded(messages, **kwargs)

    def _direct_complete_guarded(self, messages: list[dict], **kwargs: Any) -> LLMResult:
        client = self._get_direct_client()
        params = dict(
            model=self.model,
            messages=messages,
            temperature=kwargs.get("temperature", self.temperature),
            max_tokens=kwargs.get("max_tokens", self.max_tokens),
            stream=True,
            **{k: v for k, v in kwargs.items() if k not in ("temperature", "max_tokens")},
        )
        # 请求上游在最后一个 chunk 返回 usage；不支持该参数的端点退化为估算。
        params.setdefault("stream_options", {"include_usage": True})
        started = time.perf_counter()
        try:
            try:
                stream = client.chat.completions.create(**params)
            except BadRequestError:
                params.pop("stream_options", None)
                stream = client.chat.completions.create(**params)
            parts: list[str] = []
            reasoning: list[str] = []
            calls: dict[int, dict] = {}
            finish_reason = None
            usage = None
            with stream:
                for chunk in stream:
                    # 末包通常 choices 为空、只带 usage；不能因为空 choices 就跳过。
                    if getattr(chunk, "usage", None):
                        usage = chunk.usage
                    if chunk.choices:
                        choice = chunk.choices[0]
                        parts.append(choice.delta.content or "")
                        reasoning.append(getattr(choice.delta, "reasoning_content", None) or "")
                        finish_reason = choice.finish_reason or finish_reason
                        # 工具参数可能跨多个流片段，必须按 index 合并，不能只收集 content。
                        for delta in choice.delta.tool_calls or []:
                            call = calls.setdefault(delta.index, {"id": "", "type": "function",
                                                                  "function": {"name": "", "arguments": ""}})
                            if delta.id:
                                # 调用 ID 是完整标识；兼容上游重复发送，但不能拼成另一个 ID。
                                if call["id"] and call["id"] != delta.id:
                                    raise ValueError("流式工具调用标识发生冲突")
                                call["id"] = delta.id
                            if delta.function:
                                call["function"]["name"] += delta.function.name or ""
                                call["function"]["arguments"] += delta.function.arguments or ""
        except BaseException as exc:
            self._meter(started=started, messages=messages, stream=True, ok=False,
                        error_type=type(exc).__name__)
            raise
        content = "".join(parts)
        self._meter(started=started, messages=messages, usage=usage, content=content, stream=True)
        return LLMResult(content=content, tool_calls=[calls[i] for i in sorted(calls)],
                         finish_reason=finish_reason, reasoning_content="".join(reasoning) or None)

    # ------------------------------------------------------------------
    def invoke(self, messages: list[dict], **kwargs: Any) -> str:
        """非流式调用；代理探测失败后自动切直连流式。"""
        return self.invoke_result(messages, **kwargs).content

    def invoke_result(self, messages: list[dict], **kwargs: Any) -> LLMResult:
        """需要判断截断或空回复的流程保留结束原因，普通调用仍兼容返回文本。"""
        from .task_trace import span
        with span('llm','completion',model=self.model[:100]):
            return self._invoke_untraced(messages,**kwargs)

    def invoke_result_once(self, messages: list[dict], **kwargs: Any) -> LLMResult:
        """有明确等待预算的结构化任务只请求一次；仅当确有生效代理、且首次因代理超时时，切直连重发一次。"""
        from .task_trace import span
        from .provider_guard import provider_guard, ProviderBusyError
        client = self._get_direct_client() if self._proxy_broken else self._client
        with span('llm', 'structured_once', model=self.model[:100]):
            started = time.perf_counter()
            try:
                with provider_guard.slot('llm', self.api_key, self.base_url):
                    response = client.chat.completions.create(model=self.model, messages=messages,
                        temperature=self.temperature, **kwargs)
            except BaseException as exc:
                self._meter(started=started, messages=messages, ok=False,
                            error_type=type(exc).__name__)
                # 可重试 + 该实例此前未判代理坏 + 对 base_url 确有生效代理(未被 NO_PROXY 覆盖) 才切直连重发一次；
                # 无生效代理的普通上游超时不重发，避免把一次调用翻成两次付费；400 等不可重试异常原样抛给 structured 的降级链。
                if _is_retryable(exc) and not self._proxy_broken and _has_effective_proxy(self.base_url):
                    self._proxy_broken = True
                    from .task_trace import emit
                    emit('llm', 'provider_retry', 'retrying', reason='switch_direct',
                         path='once', error_type=type(exc).__name__)
                    started2 = time.perf_counter()
                    try:
                        # 旧 slot 已在其 __exit__ 退出（含 timeout 触发的 ~2s cooldown）；此处独占新 slot，非流式重发，
                        # 参数与首次完全一致（含 response_format），确保 raw.usage 计量不丢。
                        with provider_guard.slot('llm', self.api_key, self.base_url):
                            direct = self._get_direct_client().chat.completions.create(
                                model=self.model, messages=messages,
                                temperature=self.temperature, **kwargs)
                    except ProviderBusyError as busy:
                        # 准入被冷却/并发挡回（含 create 成功后租约丢失）：顶层保留原始超时原因，
                        # busy 只作 __cause__，不把"代理超时"的排障线索替换成"上游服务繁忙"。
                        self._meter(started=started2, messages=messages, ok=False,
                                    error_type=type(busy).__name__)
                        raise exc from busy
                    except BaseException as retry_exc:
                        # 直连本身失败：抛出直连那次的异常，原始超时作为 __cause__ 可追溯。
                        self._meter(started=started2, messages=messages, ok=False,
                                    error_type=type(retry_exc).__name__)
                        raise retry_exc from exc
                    choice = direct.choices[0]
                    content = choice.message.content or ""
                    self._meter(started=started2, messages=messages,
                                usage=getattr(direct, "usage", None), content=content)
                    return LLMResult(content=content, raw=direct,
                                     finish_reason=choice.finish_reason,
                                     reasoning_content=getattr(choice.message, "reasoning_content", None))
                raise
        choice = response.choices[0]
        content = choice.message.content or ""
        self._meter(started=started, messages=messages, usage=getattr(response, "usage", None),
                    content=content)
        return LLMResult(content=content, raw=response,
                         finish_reason=choice.finish_reason,
                         reasoning_content=getattr(choice.message, "reasoning_content", None))

    def invoke_tools(self, messages: list[dict], tools: list[dict], *, tool_choice="auto", **kwargs: Any) -> LLMResult:
        """原生工具调用入口，保留调用标识、参数及结束原因，不降级为文本协议。"""
        from .task_trace import span
        if not tools:
            raise ValueError("原生工具调用必须提供工具定义")
        if any(key in kwargs for key in ("tools", "stream", "n", "functions", "function_call")):
            raise ValueError("工具定义、流式模式和候选数量由工具执行器统一管理")
        with span('llm', 'function_calling', model=self.model[:100]):
            return self._invoke_untraced(messages, tools=tools, tool_choice=tool_choice, **kwargs)

    def _invoke_untraced(self,messages,**kwargs):
        if self._proxy_broken:
            return self._direct_complete(messages, **kwargs)
        started = time.perf_counter()
        try:
            from .provider_guard import provider_guard
            with provider_guard.slot('llm', self.api_key, self.base_url):
                response = self._client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    temperature=kwargs.get("temperature", self.temperature),
                    max_tokens=kwargs.get("max_tokens", self.max_tokens),
                    **{k: v for k, v in kwargs.items() if k not in ("temperature", "max_tokens")},
                )
        except Exception as exc:
            self._meter(started=started, messages=messages, ok=False,
                        error_type=type(exc).__name__)
            if _is_retryable(exc):
                from .task_trace import emit
                emit('llm','provider_retry','retrying',reason='switch_direct',error_type=type(exc).__name__)
                self._proxy_broken = True
                return self._direct_complete(messages, **kwargs)
            raise
        choice = response.choices[0]
        content = choice.message.content or ""
        self._meter(started=started, messages=messages, usage=getattr(response, "usage", None),
                    content=content)
        return LLMResult(content=content, raw=response,
                         tool_calls=[call.model_dump(exclude_none=True) for call in choice.message.tool_calls or []],
                         finish_reason=choice.finish_reason,
                         reasoning_content=getattr(choice.message, "reasoning_content", None))

    def invoke_structured(self, messages: list[dict], *, schema: Optional[dict] = None,
                          name: str = "structured", mode: str = "once", **kwargs: Any):
        """按 JSON Schema 约束解码，失败逐级降级（见 structured_output 模块）。

        单独成方法而不是塞进 invoke：降级会多发请求、且要区分"参数不被支持"与
        "网络超时"，普通文本调用不该承担这层判断。
        """
        from .structured_output import invoke_structured as _invoke_structured

        return _invoke_structured(self, messages, schema=schema, name=name, mode=mode, **kwargs)

    # 兼容旧调用名
    def complete(self, messages: list[dict], **kwargs: Any) -> str:
        return self.invoke(messages, **kwargs)

    def shutdown(self) -> None:  # 预留：统一资源清理入口
        with self._direct_lock:
            self._direct_client = None
            # 不重置共享的代理损坏标志：它是进程级状态，单实例 shutdown 无权清全进程判定。
