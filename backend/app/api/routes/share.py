"""分享页 Open Graph 壳（2.5 收尾）：让微信/微博能显示封面与标题。

为什么需要：前端是 SPA，爬虫拿到的是空 `index.html`，没有 per-post 的 meta。
这里给分享链接一个**同源**的 HTML 壳：带齐 og:* 标签，人类浏览器再 302 式跳转
回 SPA 详情页（`/plaza/s/{slug}`）。nginx 只需把 `/share/` 代理到后端。

不复制内容、不缓存、不需要登录；作者停止分享后这里也拿不到标题（404 页同样可分享）。
"""

import json
from html import escape

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from ...services.plaza_service import plaza_service

router = APIRouter(tags=["分享页"])


def _public_base(request: Request) -> str:
    """对外可访问的根地址；nginx 会带 X-Forwarded-Proto，取它才能给出 https 图片地址。"""
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "http"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto.split(',')[0].strip()}://{host}"


def _absolute(url: str | None, base: str) -> str | None:
    if not url:
        return None
    return url if url.startswith(("http://", "https://")) else f"{base}{url}"


@router.get("/share/p/{slug}", response_class=HTMLResponse)
def share_shell(slug: str, request: Request):
    try:
        detail = plaza_service.get_detail(slug, None)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="这个分享已停止或不存在") from exc

    base = _public_base(request)
    canonical = f"{base}/share/p/{slug}"
    title = f"{detail.get('title') or '旅行计划'}｜TripMind"
    city = detail.get("city") or ""
    days = detail.get("days") or 0
    span = " — ".join(filter(None, [detail.get("start_date"), detail.get("end_date")]))
    description = " · ".join(filter(None, [
        city, f"{days} 天" if days else "", span, f"由 {detail.get('author') or '旅行者'} 分享",
    ]))
    image = _absolute(detail.get("cover_url"), base)

    meta = [
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>{escape(title)}</title>",
        f'<meta name="description" content="{escape(description)}">',
        '<meta property="og:type" content="article">',
        '<meta property="og:site_name" content="TripMind 智能旅行助手">',
        f'<meta property="og:title" content="{escape(title)}">',
        f'<meta property="og:description" content="{escape(description)}">',
        f'<meta property="og:url" content="{escape(canonical)}">',
        '<meta name="twitter:card" content="summary_large_image">',
        f'<meta name="twitter:title" content="{escape(title)}">',
        f'<meta name="twitter:description" content="{escape(description)}">',
    ]
    if image:
        meta += [
            f'<meta property="og:image" content="{escape(image)}">',
            f'<meta name="twitter:image" content="{escape(image)}">',
        ]

    target = f"/plaza/s/{slug}"
    return HTMLResponse("<!doctype html><html lang=\"zh-CN\"><head>" + "".join(meta) +
                        f'<link rel="canonical" href="{escape(canonical)}">' +
                        f'<meta http-equiv="refresh" content="0;url={escape(target)}">' +
                        '</head><body style="font-family:system-ui,sans-serif;padding:32px;color:#557d8b">'
                        f'<p>正在打开分享的行程…</p>'
                        f'<p><a href="{escape(target)}">如果没有自动跳转，点这里</a></p>'
                        f'<script>location.replace({json.dumps(target)})</script>'
                        '</body></html>')
