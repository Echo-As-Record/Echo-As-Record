from dataclasses import dataclass
from json import JSONDecodeError
from typing import Any, Literal
from urllib.parse import quote

from fastapi import FastAPI, Request
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException

from ..modules.models import AppCall, AppFailure, Missing

PROBLEM_TYPE_PREFIX = "https://example.com/problems/"


@dataclass(frozen=True)
class ErrorDefinition:
    """同一类错误共享的固定定义。"""

    name: str
    title: str
    status: int

    @property
    def type_uri(self) -> str:
        return PROBLEM_TYPE_PREFIX + self.name


class ApiError(Exception):
    """一次预期的业务错误。detail 只填写可公开的说明。"""

    def __init__(
        self,
        definition: ErrorDefinition,
        detail: str | None = None,
        *,
        app_error: AppFailure | None = None,
        permission_request: Missing | None = None,
    ) -> None:
        super().__init__(definition.title)
        self.permission_request = permission_request
        self.app_error = app_error
        self.definition = definition
        self.detail = detail


INVALID_JSON = ErrorDefinition("invalid-json", "请求体不是有效的 JSON", 400)
VALIDATION_ERROR = ErrorDefinition("validation-error", "请求参数校验失败", 422)
NOT_FOUND = ErrorDefinition("not-found", "资源不存在", 404)
INTERNAL_SERVER_ERROR = ErrorDefinition("internal-server-error", "服务器内部错误", 500)

UNAUTHORIZED = ErrorDefinition("unauthorized", "未提供有效的身份凭据", 401)
FORBIDDEN = ErrorDefinition("forbidden", "无权执行此操作", 403)
RATE_LIMIT_EXCEEDED = ErrorDefinition("rate-limit-exceeded", "请求过于频繁", 429)
BAD_REQUEST = ErrorDefinition("bad-request", "请求格式错误", 400)
CONTENT_TOO_LARGE = ErrorDefinition("content-too-large", "请求体过大", 413)
UNSUPPORTED_MEDIA_TYPE = ErrorDefinition(
    "unsupported-media-type", "不支持此媒体类型", 415
)

_HTTP_ERRORS = {
    400: BAD_REQUEST,
    401: UNAUTHORIZED,
    403: FORBIDDEN,
    404: NOT_FOUND,
    405: ErrorDefinition("method-not-allowed", "不支持此请求方法", 405),
    413: CONTENT_TOO_LARGE,
    415: UNSUPPORTED_MEDIA_TYPE,
    429: RATE_LIMIT_EXCEEDED,
    500: INTERNAL_SERVER_ERROR,
}


class BodyError(BaseModel):
    pointer: str = Field(description="请求体中的 JSON Pointer URI 片段")
    detail: str = Field(description="字段错误说明")


class ParameterError(BaseModel):
    location: Literal["query", "path", "header", "cookie"] = Field(
        serialization_alias="in", description="参数所在位置"
    )
    name: str = Field(description="参数名")
    detail: str = Field(description="参数错误说明")


class Problem(BaseModel):
    """按 RFC 9457 返回给客户端的错误信息。"""

    type: str = Field(description="错误类型的完整 URI")
    title: str = Field(description="错误类型的中文短标题")
    status: int = Field(description="HTTP 状态码")
    detail: str | None = Field(default=None, description="本次错误的具体说明")
    app_error: AppFailure | None = Field(
        default=None, description="仅 app-error，不能作为平台权限提示"
    )
    permission_request: Missing | None = Field(
        default=None,
        description="仅用于应用方法缺少权限；应从当前目录核对说明和外发范围",
    )
    errors: list[BodyError | ParameterError] | None = Field(
        default=None, description="请求参数校验失败时的错误列表"
    )


def problem_responses(*definitions: ErrorDefinition) -> dict[int | str, dict[str, Any]]:
    """按状态码合并多个错误示例，保留 FastAPI 的模型注册和引用。"""
    responses: dict[int | str, dict[str, Any]] = {}
    for error in (*definitions, INTERNAL_SERVER_ERROR):
        response = responses.setdefault(
            error.status,
            {
                "model": Problem,
                "description": "",
                "content": {"application/problem+json": {"examples": {}}},
            },
        )
        examples = response["content"]["application/problem+json"]["examples"]
        example = Problem(
            type=error.type_uri,
            title=error.title,
            status=error.status,
            errors=[] if error == VALIDATION_ERROR else None,
        )
        examples[error.name] = {
            "summary": error.title,
            "value": example.model_dump(exclude_none=True),
        }
        response["description"] = "；".join(
            item["summary"] for item in examples.values()
        )
    return responses


class EuphoAPI(FastAPI):
    def openapi(self) -> dict[str, Any]:
        """FastAPI 默认将附加模型放入 application/json，错误响应只使用 problem+json。"""
        schema = super().openapi()
        # 组合请求需手工区分 JSON 与 multipart，信封共用同一个模型。
        schema["components"]["schemas"]["AppCall"] = AppCall.model_json_schema()
        # FastAPI 生成组件时把 maximum 转为 float，bigint 上界会被舍入为 2**63。
        for model in schema.get("components", {}).get("schemas", {}).values():
            for field in model.get("properties", {}).values():
                if field.get("type") == "integer" and field.get("maximum") == float(
                    2**63 - 1
                ):
                    field["maximum"] = 2**63 - 1
        for path in schema["paths"].values():
            for operation in path.values():
                for response in operation.get("responses", {}).values():
                    content = response.get("content", {})
                    if (
                        "application/problem+json" in content
                        and "application/json" in content
                    ):
                        content["application/problem+json"].update(
                            content.pop("application/json")
                        )
        return schema


def problem_response(
    definition: ErrorDefinition,
    *,
    detail: str | None = None,
    app_error: AppFailure | None = None,
    permission_request: Missing | None = None,
    errors: list[BodyError | ParameterError] | None = None,
) -> JSONResponse:
    problem = Problem(
        type=definition.type_uri,
        title=definition.title,
        status=definition.status,
        detail=detail,
        permission_request=permission_request,
        app_error=app_error,
        errors=errors,
    )
    return JSONResponse(
        status_code=problem.status,
        content=problem.model_dump(mode="json", by_alias=True, exclude_none=True),
        media_type="application/problem+json",
        headers={"Cache-Control": "no-store"},
    )


_MESSAGES = {
    "missing": "缺少必填参数",
    "string_type": "必须是字符串",
    "string_pattern_mismatch": "字符串格式不正确",
    "int_type": "必须是整数",
    "int_parsing": "必须是整数",
    "bool_type": "必须是布尔值",
    "bool_parsing": "必须是布尔值",
    "uuid_parsing": "必须是有效的 UUID",
    "uuid_type": "必须是有效的 UUID",
    "uuid_version": "UUID 版本不正确",
    "extra_forbidden": "不允许提供此字段",
    "source_type_required": "提供来源 ID 时必须同时提供来源类别",
    "event_end_invalid": "结束时间必须晚于开始时间",
    "invalid_content": "正文不能为空或超过 64 KiB",
    "invalid_edit": "至少修改一个字段，且不能同时提交正文和结构化数据",
    "timezone_invalid": "必须是 IANA 时区名",
    "file_name_invalid": "必须是单个文件名",
}

_LIMIT_MESSAGES = {
    "string_too_short": ("min_length", "长度不能少于 {} 个字符"),
    "string_too_long": ("max_length", "长度不能超过 {} 个字符"),
    "greater_than": ("gt", "必须大于 {}"),
    "greater_than_equal": ("ge", "必须大于或等于 {}"),
    "less_than": ("lt", "必须小于 {}"),
    "less_than_equal": ("le", "必须小于或等于 {}"),
}


def _validation_detail(error: dict[str, Any]) -> str:
    """只取已知的数值约束，不透传原始输入、异常文案或其他上下文。"""
    kind = error["type"]
    if kind in _LIMIT_MESSAGES:
        key, template = _LIMIT_MESSAGES[kind]
        limit = error.get("ctx", {}).get(key)
        if type(limit) in (int, float):
            return template.format(limit)
    return _MESSAGES.get(kind, "参数值不符合要求")


def _validation_item(error: dict[str, Any]) -> BodyError | ParameterError | None:
    loc = error.get("loc")
    if not loc:
        return None

    location, *path = loc
    detail = _validation_detail(error)
    if location == "body":
        # 未声明的键是用户输入，只定位到所属对象。
        if error["type"] == "extra_forbidden":
            path = path[:-1]
        elif path[-1:] == ["[key]"]:
            path = path[:-2]
        pointer = "#"
        for part in path:
            token = str(part).replace("~", "~0").replace("/", "~1")
            pointer += "/" + quote(token, safe="")
        return BodyError(pointer=pointer, detail=detail)

    # 整组参数校验失败时可能没有具体参数名，不能凭空构造一个。
    if location not in ("query", "path", "header", "cookie") or not path:
        return None
    if error["type"] == "extra_forbidden" or not isinstance(path[0], str):
        return None
    return ParameterError(location=location, name=path[0], detail=detail)


def register_error_handlers(app: FastAPI) -> None:
    """为指定的 FastAPI 应用注册错误处理器。"""

    @app.exception_handler(ApiError)
    async def handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        response = problem_response(
            exc.definition,
            detail=exc.detail,
            permission_request=exc.permission_request,
            app_error=exc.app_error,
        )
        if exc.definition.status == 401:
            response.headers["WWW-Authenticate"] = "Bearer"
        return response

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        _request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # JSON 字段本身也可能报 json_invalid，只有整个请求体解析失败才是 400。
        if isinstance(exc.__cause__, JSONDecodeError):
            return problem_response(INVALID_JSON)
        items: list[BodyError | ParameterError] = []
        for error in exc.errors():
            item = _validation_item(error)
            if item is not None:
                items.append(item)
        return problem_response(VALIDATION_ERROR, errors=items)

    @app.exception_handler(HTTPException)
    async def handle_http_error(request: Request, exc: HTTPException) -> Response:
        status = exc.status_code
        if not 400 <= status < 600:
            return await http_exception_handler(request, exc)

        definition = _HTTP_ERRORS.get(status)
        if definition is None:
            definition = ErrorDefinition(f"http-{status}", "HTTP 请求失败", status)
        response = problem_response(definition)
        # 只保留协议需要的响应头，不能用旧的内容类型或长度覆盖新响应。
        for name, value in (exc.headers or {}).items():
            if name.lower() in (
                "allow",
                "www-authenticate",
                "retry-after",
                "content-range",
            ):
                response.headers[name] = value
        return response

    @app.exception_handler(Exception)
    async def handle_internal_error(_request: Request, _exc: Exception) -> JSONResponse:
        return problem_response(INTERNAL_SERVER_ERROR)
