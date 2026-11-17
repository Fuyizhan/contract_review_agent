import unittest
from datetime import datetime
from unittest.mock import patch

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.api.auth.dependencies import get_current_user
from src.api.main import app
from src.db.crud import get_review_by_id
from src.db.models import Base, ReviewRecord, UserRecord
from src.db.session import get_db


class ReviewHistoryApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine(
            "sqlite+aiosqlite:///:memory:",
            poolclass=StaticPool,
        )
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async with self.session_factory() as db:
            user_a = UserRecord(
                id="user-a",
                username="user-a",
                hashed_password="hash",
            )
            user_b = UserRecord(
                id="user-b",
                username="user-b",
                hashed_password="hash",
            )
            db.add_all([user_a, user_b])
            db.add_all(
                [
                    ReviewRecord(
                        id="review-a-1",
                        user_id="user-a",
                        status="completed",
                        original_filename="a-old.pdf",
                        document_path="/tmp/a-old.pdf",
                        progress=1.0,
                        created_at=datetime(2026, 1, 1, 10, 0, 0),
                        updated_at=datetime(2026, 1, 1, 10, 5, 0),
                        risk_findings=[],
                        suggestions=[],
                    ),
                    ReviewRecord(
                        id="review-a-2",
                        user_id="user-a",
                        status="pending",
                        original_filename="a-new.pdf",
                        document_path="/tmp/a-new.pdf",
                        progress=0.25,
                        created_at=datetime(2026, 1, 3, 10, 0, 0),
                        updated_at=datetime(2026, 1, 3, 10, 1, 0),
                        risk_findings=[{"risk_level": "high"}, {"risk_level": "low"}],
                        suggestions=[{"priority": "high"}],
                    ),
                    ReviewRecord(
                        id="review-a-3",
                        user_id="user-a",
                        status="failed",
                        original_filename="a-failed.pdf",
                        document_path="/tmp/a-failed.pdf",
                        progress=0.1,
                        created_at=datetime(2026, 1, 2, 10, 0, 0),
                        updated_at=datetime(2026, 1, 2, 10, 1, 0),
                        risk_findings=[],
                        suggestions=[],
                    ),
                    ReviewRecord(
                        id="review-b-1",
                        user_id="user-b",
                        status="completed",
                        original_filename="b-only.pdf",
                        document_path="/tmp/b-only.pdf",
                        progress=1.0,
                        created_at=datetime(2026, 1, 4, 10, 0, 0),
                        updated_at=datetime(2026, 1, 4, 10, 5, 0),
                        risk_findings=[],
                        suggestions=[],
                    ),
                ]
            )
            await db.commit()
            self.user_a = await db.get(UserRecord, "user-a")

        async def override_get_db():
            async with self.session_factory() as db:
                try:
                    yield db
                    await db.commit()
                except Exception:
                    await db.rollback()
                    raise

        self.override_get_db = override_get_db
        self.current_user = self.user_a
        app.dependency_overrides[get_db] = override_get_db
        app.dependency_overrides[get_current_user] = lambda: self.current_user
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
        )

    async def asyncTearDown(self):
        await self.client.aclose()
        app.dependency_overrides.clear()
        await self.engine.dispose()

    async def test_history_is_user_scoped_and_newest_first(self):
        response = await self.client.get(
            "/api/v1/review/history",
            params={"page": 1, "page_size": 2},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total"], 3)
        self.assertEqual(payload["pages"], 2)
        self.assertEqual(payload["page"], 1)
        self.assertEqual(payload["page_size"], 2)
        self.assertEqual(
            [item["review_id"] for item in payload["items"]],
            ["review-a-2", "review-a-3"],
        )
        self.assertEqual(payload["items"][0]["risk_count"], 2)
        self.assertEqual(payload["items"][0]["suggestion_count"], 1)
        self.assertNotIn("b-only.pdf", [item["original_filename"] for item in payload["items"]])

    async def test_history_supports_status_filter_and_last_page(self):
        response = await self.client.get(
            "/api/v1/review/history",
            params={"page": 1, "page_size": 2, "status": "completed"},
        )
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["total"], 1)
        self.assertEqual(payload["pages"], 1)
        self.assertEqual(payload["items"][0]["review_id"], "review-a-1")

        last_page = await self.client.get(
            "/api/v1/review/history",
            params={"page": 2, "page_size": 2},
        )
        self.assertEqual(last_page.status_code, 200)
        self.assertEqual(last_page.json()["items"][0]["review_id"], "review-a-1")

    async def test_history_empty_result(self):
        response = await self.client.get(
            "/api/v1/review/history",
            params={"status": "processing"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "items": [],
                "total": 0,
                "page": 1,
                "page_size": 20,
                "pages": 0,
            },
        )

    async def test_history_rejects_invalid_query_parameters(self):
        invalid_status = await self.client.get(
            "/api/v1/review/history",
            params={"status": "unknown"},
        )
        invalid_page = await self.client.get(
            "/api/v1/review/history",
            params={"page": 0},
        )
        invalid_page_size = await self.client.get(
            "/api/v1/review/history",
            params={"page_size": 101},
        )
        self.assertEqual(invalid_status.status_code, 422)
        self.assertEqual(invalid_page.status_code, 422)
        self.assertEqual(invalid_page_size.status_code, 422)

    async def test_history_requires_authentication(self):
        current_user_override = app.dependency_overrides.pop(get_current_user)
        try:
            response = await self.client.get("/api/v1/review/history")
        finally:
            app.dependency_overrides[get_current_user] = current_user_override

        self.assertEqual(response.status_code, 401)

    async def test_detail_and_download_enforce_ownership(self):
        own_detail = await self.client.get("/api/v1/review/review-a-2")
        other_detail = await self.client.get("/api/v1/review/review-b-1")
        missing_detail = await self.client.get("/api/v1/review/not-found")
        pending_download = await self.client.get("/api/v1/review/review-a-2/report")

        self.assertEqual(own_detail.status_code, 200)
        self.assertEqual(own_detail.json()["review_id"], "review-a-2")
        self.assertEqual(other_detail.status_code, 404)
        self.assertEqual(missing_detail.status_code, 404)
        self.assertEqual(pending_download.status_code, 400)

        with patch(
            "src.api.routers.review.generate_pdf_report",
            return_value=b"%PDF-test",
        ) as generate_report:
            completed_download = await self.client.get(
                "/api/v1/review/review-a-1/report"
            )

        self.assertEqual(completed_download.status_code, 200)
        self.assertEqual(completed_download.content, b"%PDF-test")
        generate_report.assert_called_once()

    async def test_background_lookup_remains_user_agnostic(self):
        async with self.session_factory() as db:
            review = await get_review_by_id(db, "review-b-1")

        self.assertIsNotNone(review)
        self.assertEqual(review.user_id, "user-b")


if __name__ == "__main__":
    unittest.main()
