"""正文清洗：把网页抓来的证据片段变成能放进行程介绍的一句话。

背景（2026-12-05 实测）：联网草案的「资料依据」直接拼了搜索结果的原始引用，
行程页会出现"打开网易新闻 查看精彩图片…"甚至 `<table><tr><th>行程日</th>` 这类残留。
这里统一在**边界**清洗：进候选时洗一次，物化进行程时再洗一次（兜住旧缓存里的脏数据）。

原则：只做减法——剥标签、去样板句、按句收口截断；不重写、不润色、不改变原意。
"""

from __future__ import annotations

import re
from html import unescape

_STRIP_BLOCKS = re.compile(
    r"<(script|style|noscript|svg|iframe|head|footer|nav)\b[^>]*>.*?</\1>"
    # 表格整块剔除：语义上永远不是文案，剥标签后只会留下一串"行程日 时间段 交通建议"
    r"|<table\b[^>]*>.*?</table>",
    re.DOTALL | re.IGNORECASE,
)
_BLOCK_TAGS = re.compile(
    r"</?(p|div|br|li|tr|td|th|h[1-6]|section|article|blockquote|table|thead|tbody|ul|ol)[^>]*>",
    re.IGNORECASE,
)
_ANY_TAG = re.compile(r"<[^>]{0,400}>")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_SPACES = re.compile(r"[ \t\u3000\xa0]+")

# 网页样板句：与内容无关，出现在行程介绍里非常刺眼
_BOILERPLATE = re.compile(
    r"打开[^。！？；\n]{0,24}(查看精彩图片|查看大图|客户端|APP|App)"
    r"|点击(查看大图|此处|进入|展开)"
    r"|查看原文|阅读原文|原文链接|本文来自|本文转载|责任编辑[:：]?\S*"
    r"|来源[:：]\s*\S*|扫码\S{0,8}|长按\S{0,8}识别|关注公众号|侵权\S{0,6}"
    r"|版权所有|上一篇|下一篇|相关阅读|广告"
    # 内部决策备注：给模型看的，不该出现在用户眼前的介绍里
    r"|地图身份待[^。；]*|网页推荐依据不足"
)


def plain_text(raw: str, *, keep_lines: bool = False) -> str:
    """HTML → 纯文本。keep_lines=False 时压缩成单行（介绍用），否则保留段落。"""
    if not raw:
        return ""
    text = _STRIP_BLOCKS.sub(" ", raw)
    text = _COMMENT.sub(" ", text)
    text = _BLOCK_TAGS.sub("\n" if keep_lines else " ", text)
    text = _ANY_TAG.sub(" ", text)
    text = unescape(text)
    if not keep_lines:
        return _SPACES.sub(" ", text.replace("\n", " ")).strip()
    lines = [_SPACES.sub(" ", line).strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line)


def _drop_boilerplate(text: str) -> str:
    """按句切分后丢掉命中样板词的分句，尽量不把整段扔光。"""
    parts = re.split(r"(?<=[。！？；;!?])", text)
    kept = [part for part in parts if part.strip() and not _BOILERPLATE.search(part)]
    return "".join(kept).strip()


def evidence_excerpt(raw: str, limit: int = 90) -> str:
    """把网页引用压成一句 ≤limit 字的话，落在句子边界上，不硬切半句。"""
    text = _drop_boilerplate(plain_text(raw))
    text = text.strip(" 　;；,，、·-—…")
    if not text:
        return ""
    if len(text) <= limit:
        return text
    window = text[:limit]
    cut = max(window.rfind(mark) for mark in ("。", "！", "？", "；", ";"))
    if cut >= limit * 0.4:
        return window[: cut + 1].strip()
    return window.rstrip(" 　;；,，、") + "…"


def clean_reason(raw: str, limit: int = 90) -> str:
    """推荐理由同理；已经是干净中文的句子会原样返回。"""
    return evidence_excerpt(raw, limit=limit)


def clean_description(raw: str, limit: int = 240) -> str:
    """景点介绍：多段理由用「；」连接，整段限长，避免整页文案堆进卡片。"""
    text = plain_text(raw)
    text = _BOILERPLATE.sub("", text)
    text = re.sub(r"[；;]+", "；", text)
    text = re.sub(r"；\s*；", "；", text).strip(" ；;")
    if len(text) > limit:
        text = evidence_excerpt(text, limit=limit)
    return text
