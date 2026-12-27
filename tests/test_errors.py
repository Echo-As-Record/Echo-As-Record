import unittest
from dataclasses import FrozenInstanceError
from typing import Annotated, Self

from fastapi import Cookie, FastAPI, Header, HTTPException, Query
from fastapi.testclient import TestClient
from pydantic import UUID7, BaseModel, Field, Json, model_validator

from src.eupho_core.http.errors import (
    ApiError,
    ErrorDefinition,
    register_error_handlers,
)
from src.eupho_core.server import app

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


class Credentials(BaseModel, extra="forbid"):
    username: str = Field(min_length=3)
    password: str = Field(min_length=8)


class Entry(BaseModel):
    value: int = Field(alias="a/b~c #")
    options: Json[list[int]]


class Filters(BaseModel, extra="forbid"):
    start: int
    end: int

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if self.start >= self.end:
            raise ValueError("internal range error")
        return self


@test_app.get("/range")
def query_range(filters: Annotated[Filters, Query()]) -> None:
    pass


@test_app.post("/credentials")
def credentials(data: Credentials) -> None:
    pass


@test_app.post("/entries")
def entries(data: list[Entry]) -> None:
    pass


@test_app.get("/items/{item_id}")
def items(
    item_id: UUID7,
    limit: Annotated[int, Query(ge=1)],
    x_flag: Annotated[bool, Header()],
    page: Annotated[int, Cookie()],
) -> None:
    pass


@test_app.get("/http-error/{status}")
def http_error(status: int) -> None:
    raise HTTPException(
        status,
        detail="private detail",
        headers={
            "Content-Type": "text/plain",
            "X-Private": "secret",
            "Retry-After": "30",
        },
    )


@test_app.get("/failure")
def failure() -> None:
    raise RuntimeError("private exception")


class HttpErrorTest(unittest.TestCase):
    def test_missing_route(self) -> None:
        with TestClient(app) as client:
            response = client.get("/missing")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.headers["content-type"], "application/problem+json")
        self.assertEqual(
            response.json(),
            {
                "type": "https://example.com/problems/not-found",
                "title": "资源不存在",
                "status": 404,
            },
        )

    def test_wrong_method_keeps_allow(self) -> None:
        with TestClient(app) as client:
            response = client.post("/info")

        self.assertEqual(response.status_code, 405)
        self.assertEqual(response.headers["allow"], "GET")
        self.assertEqual(
            response.json()["type"], "https://example.com/problems/method-not-allowed"
        )

    def test_http_error_keeps_only_public_information(self) -> None:
        with TestClient(test_app) as client:
            for status, name in ((429, "rate-limit-exceeded"), (503, "http-503")):
                with self.subTest(status=status):
                    response = client.get(f"/http-error/{status}")
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(
                        response.headers["content-type"], "application/problem+json"
                    )
                    self.assertEqual(response.headers["retry-after"], "30")
                    self.assertNotIn("x-private", response.headers)
                    self.assertEqual(
                        response.json()["type"], f"https://example.com/problems/{name}"
                    )
                    self.assertEqual(response.json()["status"], status)
                    self.assertNotIn("private", response.text)

    def test_unexpected_exception_returns_generic_problem(self) -> None:
        # Starlette 发送 500 后仍向服务器抛出原异常，这里只检查客户端看到的响应。
        with TestClient(test_app, raise_server_exceptions=False) as client:
            response = client.get("/failure")

        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.headers["content-type"], "application/problem+json")
        self.assertEqual(
            response.json(),
            {
                "type": "https://example.com/problems/internal-server-error",
                "title": "服务器内部错误",
                "status": 500,
            },
        )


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


class ValidationErrorTest(unittest.TestCase):
    def test_invalid_json_has_no_field_errors(self) -> None:
        with TestClient(test_app) as client:
            response = client.post(
                "/credentials",
                content=b'{"password":"demo-secret",',
                headers={"Content-Type": "application/json"},
            )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.headers["content-type"], "application/problem+json")
        self.assertEqual(
            response.json(),
            {
                "type": "https://example.com/problems/invalid-json",
                "title": "请求体不是有效的 JSON",
                "status": 400,
            },
        )

    def test_all_field_errors_without_input_values(self) -> None:
        with TestClient(test_app) as client:
            response = client.post(
                "/credentials", json={"username": "a", "password": "demo7"}
            )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.headers["content-type"], "application/problem+json")
        self.assertEqual(
            response.json(),
            {
                "type": "https://example.com/problems/validation-error",
                "title": "请求参数校验失败",
                "status": 422,
                "errors": [
                    {"pointer": "#/username", "detail": "长度不能少于 3 个字符"},
                    {"pointer": "#/password", "detail": "长度不能少于 8 个字符"},
                ],
            },
        )

    def test_missing_body_points_to_root(self) -> None:
        with TestClient(test_app) as client:
            response = client.post("/credentials")

        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()["errors"], [{"pointer": "#", "detail": "缺少必填参数"}]
        )

    def test_missing_and_extra_fields_do_not_expose_body(self) -> None:
        with TestClient(test_app) as client:
            response = client.post(
                "/credentials",
                json={"password": "demo-secret", "private-key": "private-value"},
            )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()["errors"],
            [
                {"pointer": "#/username", "detail": "缺少必填参数"},
                {"pointer": "#", "detail": "不允许提供此字段"},
            ],
        )
        self.assertNotIn("demo-secret", response.text)
        self.assertNotIn("private-", response.text)

    def test_nested_pointer_and_invalid_json_inside_a_field(self) -> None:
        with TestClient(test_app) as client:
            response = client.post(
                "/entries", json=[{"a/b~c #": "bad", "options": "{"}]
            )

        self.assertEqual(response.status_code, 422)
        self.assertEqual(
            response.json()["errors"],
            [
                {"pointer": "#/0/a~1b~0c%20%23", "detail": "必须是整数"},
                {"pointer": "#/0/options", "detail": "参数值不符合要求"},
            ],
        )

    def test_query_errors_without_a_safe_parameter_name(self) -> None:
        with TestClient(test_app) as client:
            for query in ("start=2&end=1", "start=1&end=2&private-key=secret"):
                with self.subTest(query=query):
                    response = client.get(f"/range?{query}")
                    self.assertEqual(response.status_code, 422)
                    self.assertEqual(response.json()["errors"], [])
                    self.assertNotIn("private-key", response.text)
                    self.assertNotIn("internal range error", response.text)

    def test_parameters_use_location_and_name(self) -> None:
        with TestClient(test_app) as client:
            response = client.get(
                "/items/bad?limit=0", headers={"x-flag": "bad", "cookie": "page=bad"}
            )

        self.assertEqual(response.status_code, 422)
        self.assertCountEqual(
            response.json()["errors"],
            [
                {"in": "path", "name": "item_id", "detail": "必须是有效的 UUID"},
                {"in": "query", "name": "limit", "detail": "必须大于或等于 1"},
                {"in": "header", "name": "x-flag", "detail": "必须是布尔值"},
                {"in": "cookie", "name": "page", "detail": "必须是整数"},
            ],
        )
