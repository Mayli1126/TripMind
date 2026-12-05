"""广场（2.5 一期）路由：分享发布/停止 + 公共详情 + 封面。"""
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from ...services.plaza_service import plaza_service
from .auth import current_user

router = APIRouter(prefix="/plaza", tags=["plaza"])


class PlazaPostCreate(BaseModel):
    trip_id: str
    hide_budget: bool = True


@router.post("/posts")
def create_post(payload: PlazaPostCreate, request: Request):
    try:
        return plaza_service.create_post(payload.trip_id, current_user(request)["id"],
                                         hide_budget=payload.hide_budget)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc


@router.get("/posts")
def list_posts(request: Request, sort: str = "latest", limit: int = 24, offset: int = 0):
    """广场列表（公开）：无需登录即可浏览。"""
    return plaza_service.list_posts(sort=sort, limit=min(max(limit, 1), 60),
                                    offset=max(offset, 0))


@router.get("/trips/{trip_id}/post")
def my_trip_post(trip_id: str, request: Request):
    """当前用户该行程的分享状态（未分享返回 null）——分享按钮的回显依据。"""
    try:
        return plaza_service.trip_post(trip_id, current_user(request)["id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc


@router.delete("/posts/{post_id}", status_code=204)
def delete_post(post_id: str, request: Request):
    try:
        plaza_service.delete_post(post_id, current_user(request)["id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="分享不存在") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="只能停止自己的分享") from exc


class PlazaNoteUpdate(BaseModel):
    attraction: str
    text: str = ""


@router.put("/posts/{post_id}/notes")
def set_share_note(post_id: str, payload: PlazaNoteUpdate, request: Request):
    """分享者给某个景点加一句话（可选）；传空文本即删除。"""
    try:
        notes = plaza_service.set_note(post_id, current_user(request)["id"],
                                       payload.attraction, payload.text)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="分享不存在") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail="只有分享者可以写这段文字") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"notes": notes}


@router.post("/posts/{post_id}/like")
def toggle_like(post_id: str, request: Request):
    try:
        return plaza_service.toggle_like(post_id, current_user(request)["id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="分享不存在或已停止") from exc


@router.post("/posts/{post_id}/favorite")
def toggle_favorite(post_id: str, request: Request):
    try:
        return plaza_service.toggle_favorite(post_id, current_user(request)["id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="分享不存在或已停止") from exc




@router.get("/favorites")
def list_favorites(request: Request, limit: int = 24, offset: int = 0):
    """我的收藏（只读引用）：收藏的帖子随作者更新而更新。"""
    return plaza_service.list_favorites(current_user(request)["id"],
                                        limit=min(max(limit, 1), 60), offset=max(offset, 0))


@router.get("/posts/{slug}")
def get_post(slug: str, request: Request):
    """公共详情（登录可选）：未登录 visited 也能看；is_owner 依据登录态判定。"""
    viewer_id = None
    try:
        viewer_id = current_user(request)["id"]
    except HTTPException:
        pass
    try:
        return plaza_service.get_detail(slug, viewer_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="分享不存在或已被作者删除") from exc


@router.get("/posts/{slug}/cover")
def post_cover(slug: str):
    from fastapi.responses import FileResponse
    try:
        path, media_type = plaza_service.cover_file(slug)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="封面不存在") from exc
    return FileResponse(path, media_type=media_type)
