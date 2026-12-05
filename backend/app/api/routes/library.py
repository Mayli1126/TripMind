"""个人行程库接口。"""

from fastapi import APIRouter, File, HTTPException, Request, Response, UploadFile, status
from ..auth import current_user
from ...services.auth_service import auth_service

from ...models.schemas import (
    SavedTripCreate,
    SavedTripDetail,
    SavedTripSummary,
    SavedTripUpdate,
    TripProgressResponse,
    TripProgressUpdate,
    UserPreferences,
)
from ...services.trip_store_service import trip_store_service
from ...services.trip_memory_service import TripMemoryService

_trip_memory = TripMemoryService()
from ...models.trip_assistant import AssistantRequest, AssistantResponse, AssistantRevisionRequest
from ...models.schemas import PlanningJobResponse
from ...services.trip_assistant_service import answer_trip
from ...services.planning_application_service import submit_saved_revision
from ...services.quota_service import enforce_planning_quota
from ...models.patch import ManualRevisionRequest
from ...models.schemas import (TripExpenseCreate, TripExpenseOut, TripExpenseSummary,
                               TripFeedbackRequest, TripNoteCreate, TripNoteOut,
                               TripNoteUpdate, TripPhotoOut)
from ...models.schemas import TripPlan

router = APIRouter(prefix="/library", tags=["个人行程库"])


@router.get("/memories/layers")
def list_memory_layers(request: Request):
    """分层列出用户的长期记忆（语义/情景/程序），推断记忆带 source 标记。"""
    from ...services import memory_store
    return memory_store.entries_by_layer(current_user(request)["id"])


@router.delete("/memories/layers/{entry_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_memory_layer(entry_id: str, request: Request):
    """删除一条长期记忆；只能删除自己的条目。"""
    from ...services import memory_store
    if not memory_store.delete_entry(current_user(request)["id"], entry_id):
        raise HTTPException(status_code=404, detail="记忆条目不存在或已删除")



@router.post("/trips", response_model=SavedTripDetail, status_code=status.HTTP_201_CREATED)
def create_trip(payload: SavedTripCreate, request: Request):
    return trip_store_service.create_trip(payload, owner_id=current_user(request)["id"])


@router.get("/trips", response_model=list[SavedTripSummary])
def list_trips(request: Request):
    trips = trip_store_service.list_trips(owner_id=current_user(request)["id"])
    # 封面取第一个带图的景点（规划本身不带图，按需解析并缓存）
    from ...services.trip_cover_service import trip_cover_service
    return trip_cover_service.attach(trips)


@router.get("/trips/{trip_id}", response_model=SavedTripDetail)
def get_trip(trip_id: str):
    try:
        return trip_store_service.get_trip(trip_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc


@router.post("/trips/{trip_id}/versions", response_model=SavedTripDetail)
def add_version(trip_id: str, payload: SavedTripUpdate):
    if payload.base_version is None:
        raise HTTPException(428, '缺少行程基础版本，请刷新页面后重试')
    try:
        return trip_store_service.add_version(trip_id, payload)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _assistant_trip(trip_id: str, base_version: int):
    try:
        trip = trip_store_service.get_trip(trip_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    if trip.current_version != base_version:
        raise HTTPException(status_code=409, detail="行程已更新，请刷新对话并基于最新版本重新提问")
    return trip


@router.post("/trips/{trip_id}/revision-preview", response_model=TripPlan)
def manual_revision_preview(trip_id: str, payload: ManualRevisionRequest):
    """从已保存版本生成手动修改预览；确认后仍通过统一版本接口保存。"""
    from ...graphs.revision_graph import run_manual_revision
    trip = _assistant_trip(trip_id, payload.base_version)
    result = run_manual_revision(trip.request, trip.plan, payload)
    # 路线计算期间版本可能变化，返回预览前再检查一次，保存时还会再次检查。
    _assistant_trip(trip_id, payload.base_version)
    return result


@router.post("/trips/{trip_id}/assistant/messages", response_model=AssistantResponse)
def assistant_message(trip_id: str, payload: AssistantRequest, request: Request):
    from ...config import get_settings
    settings = get_settings()
    trip = _assistant_trip(trip_id, payload.base_version)
    if settings.redis_enabled and settings.chat_quota_per_day > 0:
        from ...infrastructure import redis_client
        allowed, _ = redis_client.quota_check_and_incr(current_user(request)["id"], settings.chat_quota_per_day, scope="chat")
        if not allowed:
            raise HTTPException(status_code=429, detail="今日对话次数已达上限")
    from ...services.conversation_summary_service import summary_for
    from ...services.conversation_store import memory_context
    summary_context, summary = summary_for(current_user(request)['id'], payload.conversation_id, 'trip', trip_id)
    try:
        result = answer_trip(trip, payload, summary_context, memory_context(current_user(request)['id'], trip.city))
        result.conversation_summary = summary
    except Exception as exc:
        raise HTTPException(status_code=502, detail="暂时未能回答，请稍后重试；行程没有变化") from exc
    _assistant_trip(trip_id, payload.base_version)
    return result


@router.post("/trips/{trip_id}/assistant/revision-jobs", response_model=PlanningJobResponse, status_code=202)
def assistant_revision(trip_id: str, payload: AssistantRevisionRequest, request: Request):
    return submit_saved_revision(request, trip_id, payload, _assistant_trip)


@router.post("/trips/{trip_id}/versions/{version}/restore", response_model=SavedTripDetail)
def restore_version(trip_id: str, version: int, base_version: int):
    try:
        return trip_store_service.restore_version(trip_id, version, base_version)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程或历史版本不存在") from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post('/trips/{trip_id}/refresh-advisories')
def refresh_advisories(trip_id: str, request: Request):
    from ...services.advisory_refresh_service import refresh_trip
    try:
        trip = trip_store_service.get_trip(trip_id)
    except KeyError as exc:
        raise HTTPException(404, '行程不存在') from exc
    enforce_planning_quota(current_user(request)["id"])
    result = refresh_trip(trip)
    return {**result, 'trip': trip_store_service.get_trip(trip_id)}


@router.delete("/trips/{trip_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_trip(trip_id: str):
    try:
        trip_store_service.delete_trip(trip_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/preferences", response_model=UserPreferences)
def get_preferences(request: Request):
    return auth_service.preferences(current_user(request)["id"])


@router.put("/preferences", response_model=UserPreferences)
def save_preferences(preferences: UserPreferences, request: Request):
    try:
        return auth_service.save_preferences(current_user(request)["id"], preferences)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/trips/{trip_id}/commit", response_model=SavedTripDetail)
def commit_trip(trip_id: str, request: Request):
    """用户拍板「这趟定下来了」→ 触发语义蒸馏（后台 best-effort，不阻塞响应）。"""
    from ...services import memory_distill_service
    try:
        detail = trip_store_service.commit_trip(trip_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    memory_distill_service.schedule_distill(
        memory_distill_service.distill_semantic,
        current_user(request)["id"], detail.request, detail.plan)
    return detail


@router.post("/trips/{trip_id}/feedback", response_model=SavedTripDetail)
def trip_feedback(trip_id: str, payload: TripFeedbackRequest, request: Request):
    """成行回访：用户拍板「去了/没去」→ 去了则触发情景蒸馏（后台 best-effort）。"""
    from ...services import memory_distill_service, memory_store
    try:
        detail = trip_store_service.trip_feedback(trip_id, payload.went, payload.note)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if payload.went:
        user_id = current_user(request)["id"]
        visited = [item.item_key for item in trip_store_service.get_progress(trip_id).items
                   if item.completed]
        memory_distill_service.schedule_distill(
            memory_distill_service.distill_episodic,
            user_id, detail.request, detail.plan, visited, payload.note)
        # 程序记忆：成行意味着行为链完整，收割整条版本链的编辑倾向
        memory_distill_service.schedule_distill(
            memory_distill_service.harvest_procedural, user_id, trip_id)
    return detail


@router.get("/trips/{trip_id}/progress", response_model=TripProgressResponse)
def get_trip_progress(trip_id: str):
    try:
        return trip_store_service.get_progress(trip_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc


@router.put("/trips/{trip_id}/progress/{item_key}", response_model=TripProgressResponse)
def update_trip_progress(trip_id: str, item_key: str, payload: TripProgressUpdate):
    if payload.base_version is None or 'expected_revision' not in payload.model_fields_set:
        raise HTTPException(428, '缺少状态版本，请刷新页面后重试')
    try:
        return trip_store_service.set_progress(trip_id, item_key, payload.completed,
                                               payload.expected_revision, payload.base_version)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


# ---- 旅行手账（2.4）：相册 / 便签 / 花销计算器 ----
# 定位：已拍板落地的行程才可写；事实全部来自用户输入，系统只提供计划骨架。

def _photo_payload(trip_id: str, photo: dict) -> dict:
    return {"id": photo["id"], "created_at": photo["created_at"],
            "url": f"/api/library/trips/{trip_id}/photos/{photo['id']}/file"}


@router.post("/trips/{trip_id}/photos", response_model=TripPhotoOut)
async def upload_trip_photo(trip_id: str, request: Request, file: UploadFile = File(...)):
    data = await file.read()
    try:
        photo = _trip_memory.add_photo(trip_id, current_user(request)["id"],
                                       file.filename or "", data)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return _photo_payload(trip_id, photo)


@router.get("/trips/{trip_id}/photos", response_model=list[TripPhotoOut])
def list_trip_photos(trip_id: str, request: Request):
    try:
        photos = _trip_memory.photos(trip_id, current_user(request)["id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    return [_photo_payload(trip_id, p) for p in photos]


@router.get("/trips/{trip_id}/photos/{photo_id}/file")
def get_trip_photo_file(trip_id: str, photo_id: str, request: Request):
    from fastapi.responses import FileResponse
    try:
        path, media_type = _trip_memory.photo_file(trip_id, current_user(request)["id"], photo_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="照片不存在") from exc
    except PermissionError as exc:
        raise HTTPException(status_code=404, detail="照片不存在") from exc
    return FileResponse(path, media_type=media_type)


@router.delete("/trips/{trip_id}/photos/{photo_id}", status_code=204)
def delete_trip_photo(trip_id: str, photo_id: str, request: Request):
    try:
        _trip_memory.delete_photo(trip_id, current_user(request)["id"], photo_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="照片不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/trips/{trip_id}/notes", response_model=TripNoteOut)
def add_trip_note(trip_id: str, payload: TripNoteCreate, request: Request):
    try:
        return _trip_memory.add_note(trip_id, current_user(request)["id"], payload.content)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/trips/{trip_id}/notes", response_model=list[TripNoteOut])
def list_trip_notes(trip_id: str, request: Request):
    try:
        return _trip_memory.notes(trip_id, current_user(request)["id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc


@router.patch("/trips/{trip_id}/notes/{note_id}", response_model=TripNoteOut)
def update_trip_note(trip_id: str, note_id: str, payload: TripNoteUpdate, request: Request):
    try:
        return _trip_memory.update_note(trip_id, current_user(request)["id"], note_id, payload.content)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="便签不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.delete("/trips/{trip_id}/notes/{note_id}", status_code=204)
def delete_trip_note(trip_id: str, note_id: str, request: Request):
    try:
        _trip_memory.delete_note(trip_id, current_user(request)["id"], note_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="便签不存在") from exc


@router.post("/trips/{trip_id}/expenses", response_model=TripExpenseOut)
def add_trip_expense(trip_id: str, payload: TripExpenseCreate, request: Request):
    try:
        return _trip_memory.add_expense(
            trip_id, current_user(request)["id"], amount=payload.amount,
            category=payload.category, note=payload.note, spent_at=payload.spent_at)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/trips/{trip_id}/expenses", response_model=TripExpenseSummary)
def trip_expense_summary(trip_id: str, request: Request):
    try:
        return _trip_memory.expense_summary(trip_id, current_user(request)["id"])
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="行程不存在") from exc


@router.delete("/trips/{trip_id}/expenses/{expense_id}", status_code=204)
def delete_trip_expense(trip_id: str, expense_id: str, request: Request):
    try:
        _trip_memory.delete_expense(trip_id, current_user(request)["id"], expense_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail="记录不存在") from exc
