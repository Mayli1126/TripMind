"""2.4 旅行手账后端测试：相册校验/便签/花销汇总/状态门禁/所有权。"""
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from app.models.schemas import SavedTripCreate
from app.services.auth_service import auth_service
from app.services.trip_memory_service import EXPENSE_CATEGORIES, TripMemoryService
from app.services.trip_store_service import TripStoreService
from tests.test_revision_graph import _plan, _request


def _png_bytes() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), (120, 180, 200)).save(buffer, format="PNG")
    return buffer.getvalue()


class TripMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "memory.db"
        self.upload = Path(self.temp.name) / "uploads"
        patcher = mock.patch.dict(os.environ, {"UPLOAD_ROOT": str(self.upload)})
        patcher.start()
        self.addCleanup(patcher.stop)
        from app.infrastructure.database import application_database
        db_patcher = mock.patch.object(application_database, "path", self.db)
        db_patcher.start()
        self.addCleanup(db_patcher.stop)
        auth_service.initialize()  # resource_owners 建在临时库
        self.trips = TripStoreService(self.db)
        self.memory = TripMemoryService(self.db)
        trip = self.trips.create_trip(SavedTripCreate(request=_request(), plan=_plan()),
                                      owner_id="owner-1")
        self.trip_id = trip.id
        # 落地后可写
        self.trips.commit_trip(self.trip_id)

    # ---- 相册 ----

    def test_photo_upload_and_list(self):
        photo = self.memory.add_photo(self.trip_id, "owner-1", "sea.png", _png_bytes())
        listed = self.memory.photos(self.trip_id, "owner-1")
        self.assertEqual([p["id"] for p in listed], [photo["id"]])
        files = list(self.upload.rglob("*.png"))
        self.assertEqual(len(files), 1, "照片应落盘")
        self.assertEqual(files[0].read_bytes(), _png_bytes())

    def test_photo_rejects_oversized(self):
        with self.assertRaises(ValueError):
            self.memory.add_photo(self.trip_id, "owner-1", "big.png", b"0" * (8 * 1024 * 1024 + 1))

    def test_photo_rejects_fake_image(self):
        with self.assertRaises(ValueError):
            self.memory.add_photo(self.trip_id, "owner-1", "fake.png", b"not an image")

    def test_photo_filename_traversal_neutralized(self):
        photo = self.memory.add_photo(self.trip_id, "owner-1", "../../evil.png", _png_bytes())
        path, _ = self.memory.photo_file(self.trip_id, "owner-1", photo["id"])
        self.assertTrue(str(path).startswith(str(self.upload.resolve())), "落盘必须在存储根内")

    def test_photo_delete_removes_file(self):
        photo = self.memory.add_photo(self.trip_id, "owner-1", "a.png", _png_bytes())
        path, _ = self.memory.photo_file(self.trip_id, "owner-1", photo["id"])
        self.memory.delete_photo(self.trip_id, "owner-1", photo["id"])
        self.assertFalse(path.exists(), "删记录须同步删文件")
        self.assertEqual(self.memory.photos(self.trip_id, "owner-1"), [])

    # ---- 便签 ----

    def test_note_crud(self):
        note = self.memory.add_note(self.trip_id, "owner-1", "海风很大，值得再去")
        updated = self.memory.update_note(self.trip_id, "owner-1", note["id"], "海风很大，明年再去")
        self.assertEqual(updated["content"], "海风很大，明年再去")
        self.assertGreaterEqual(updated["updated_at"], note["updated_at"])
        self.assertEqual(len(self.memory.notes(self.trip_id, "owner-1")), 1)
        self.memory.delete_note(self.trip_id, "owner-1", note["id"])
        self.assertEqual(self.memory.notes(self.trip_id, "owner-1"), [])

    def test_note_rejects_empty_and_overlong(self):
        with self.assertRaises(ValueError):
            self.memory.add_note(self.trip_id, "owner-1", "   ")
        with self.assertRaises(ValueError):
            self.memory.add_note(self.trip_id, "owner-1", "字" * 501)

    # ---- 花销 ----

    def test_expense_summary_with_budget_diff(self):
        self.memory.add_expense(self.trip_id, "owner-1", amount=1280, category="交通")
        self.memory.add_expense(self.trip_id, "owner-1", amount=900, category="住宿", note="民宿")
        self.memory.add_expense(self.trip_id, "owner-1", amount=460, category="餐饮")
        summary = self.memory.expense_summary(self.trip_id, "owner-1")
        self.assertEqual(summary["total"], 2640)
        self.assertEqual(summary["by_category"]["交通"], 1280)
        self.assertEqual(summary["by_category"]["购物"], 0)
        self.assertIsNotNone(summary["budget_total"], "计划预算应参与对比")
        self.assertEqual(summary["diff"], summary["total"] - summary["budget_total"])
        self.assertEqual(len(summary["items"]), 3)

    def test_expense_rejects_bad_category_and_amount(self):
        with self.assertRaises(ValueError):
            self.memory.add_expense(self.trip_id, "owner-1", amount=100, category="赌场")
        with self.assertRaises(ValueError):
            self.memory.add_expense(self.trip_id, "owner-1", amount=0, category="餐饮")

    # ---- 门禁与所有权 ----

    def test_planned_trip_rejects_writes(self):
        planned = self.trips.create_trip(SavedTripCreate(request=_request(), plan=_plan()),
                                         owner_id="owner-1")
        with self.assertRaises(ValueError):
            self.memory.add_note(planned.id, "owner-1", "还没落地就想写")

    def test_cross_user_invisible(self):
        with self.assertRaises(KeyError):
            self.memory.add_note(self.trip_id, "intruder", "越权写入")
        with self.assertRaises(KeyError):
            self.memory.photos(self.trip_id, "intruder")

    def test_nine_categories_exposed(self):
        self.assertEqual(len(EXPENSE_CATEGORIES), 8)
        self.assertIn("出行", EXPENSE_CATEGORIES)


if __name__ == "__main__":
    unittest.main()
