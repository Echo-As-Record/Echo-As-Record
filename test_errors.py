import unittest
from dataclasses import FrozenInstanceError

from fastapi import FastAPI
from fastapi.testclient import TestClient

from errors import ApiError, ErrorDefinition, register_error_handlers
from main import app

TEST_CONFLICT = ErrorDefinition(name="test-conflict", title="测试资源冲突", status=409)

# 只在独立的测试应用中触发错误，不向正式服务添加路由。
test_app = FastAPI()
register_error_handlers(test_app)


@test_app.get("/conflict")
def conflict() -> None:
    raise ApiError(TEST_CONFLICT)


@test_app.get("/conflict-with-detail")
def conflict_with_detail() -> None:
    raise ApiError(TEST_CONFLICT, detail="请刷新后重试。")


class ApiErrorTest(unittest.TestCase):
    def test_definition_is_frozen(self) -> None:
        for name in ("name", "title", "status"):
            with self.subTest(field=name), self.assertRaises(FrozenInstanceError):
                setattr(TEST_CONFLICT, name, None)

    def test_handler_registered_on_main_app(self) -> None:
        self.assertIn(ApiError, app.exception_handlers)

    def test_problem_response(self) -> None:
        with TestClient(test_app) as client:
            response = client.get("/conflict")

        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.headers["content-type"], "application/problem+json")
        self.assertEqual(
            response.json(),
            {
                "type": "https://example.com/problems/test-conflict",
                "title": "测试资源冲突",
                "status": 409,
            },
        )

    def test_detail_is_specific_to_one_request(self) -> None:
        with TestClient(test_app) as client:
            first = client.get("/conflict-with-detail")
            second = client.get("/conflict")

        self.assertEqual(first.json()["detail"], "请刷新后重试。")
        self.assertNotIn("detail", second.json())
