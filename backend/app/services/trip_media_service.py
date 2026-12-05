"""旅行手账照片存储：本地磁盘实现，收敛为单模块便于将来迁云存储。

存储根：UPLOAD_ROOT 环境变量（缺省 backend/data/uploads）。
路径：{root}/{user_id}/{trip_id}/{uuid}.{ext}
安全：UUID 文件名（原始文件名不落盘，杜绝路径穿越）、白名单扩展名、
Pillow 校验真实图片格式、大小上限 8MB。
"""
from __future__ import annotations

import io
import os
import uuid
from pathlib import Path

from ..infrastructure.applog import get_logger

logger = get_logger(__name__)

MAX_BYTES = 8 * 1024 * 1024
MAX_PHOTOS_PER_TRIP = 100
ALLOWED_EXT = {"jpg": "image/jpeg", "jpeg": "image/jpeg",
               "png": "image/png", "webp": "image/webp"}


def upload_root() -> Path:
    return Path(os.getenv("UPLOAD_ROOT") or Path(__file__).resolve().parents[2] / "data" / "uploads")


class PhotoRejected(ValueError):
    """上传被拒（超限/格式不符/非真实图片），message 直接面向用户。"""


def save_photo(user_id: str, trip_id: str, filename: str, data: bytes) -> str:
    """校验并落盘，返回相对路径（存库用）。"""
    if len(data) > MAX_BYTES:
        raise PhotoRejected("照片超过 8MB 上限，请压缩后再传")
    ext = Path(filename or "").suffix.lower().lstrip(".")
    if ext == "jpeg":
        ext = "jpg"
    if ext not in ALLOWED_EXT:
        raise PhotoRejected("仅支持 jpg / png / webp 格式")
    try:
        from PIL import Image
        with Image.open(io.BytesIO(data)) as image:
            image.verify()
    except Exception as exc:
        raise PhotoRejected("文件不是有效图片") from exc
    relative = f"{user_id}/{trip_id}/{uuid.uuid4().hex}.{ext}"
    target = upload_root() / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return relative


def delete_photo(relative: str) -> None:
    """删除照片文件；文件已不存在时静默（幂等）。"""
    if not relative:
        return
    path = upload_root() / relative
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("删除照片文件失败：%s", relative)


def photo_path(relative: str) -> Path:
    """相对路径 → 绝对路径；越界（穿越）一律拒绝。"""
    root = upload_root().resolve()
    target = (root / relative).resolve()
    if not str(target).startswith(str(root)):
        raise PermissionError("非法照片路径")
    return target


def media_type(relative: str) -> str:
    ext = Path(relative).suffix.lower().lstrip(".")
    return ALLOWED_EXT.get(ext, "application/octet-stream")
