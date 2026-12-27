import unittest
from types import UnionType
from typing import Union, get_args, get_origin

from fastapi.datastructures import DefaultPlaceholder
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.utils import is_body_allowed_for_status_code
from pydantic import BaseModel

from tests.support import app


def uses_model(annotation: object) -> bool:
    """检查接口边界的模型声明，不展开模型内部字段。"""
    if get_origin(annotation) in (Union, UnionType):
        return all(uses_model(t) for t in get_args(annotation) if t is not type(None))
    if get_origin(annotation) is list:
        items = get_args(annotation)
        return bool(items) and uses_model(items[0])
    return isinstance(annotation, type) and issubclass(annotation, BaseModel)


def is_json(media: str | None) -> bool:
    mime = (media or "").partition(";")[0].strip().lower()
    return mime == "application/json" or mime.endswith("+json")


class ApiContractTest(unittest.TestCase):
    def test_error_documentation(self) -> None:
        schema = app.openapi()
        models = schema["components"]["schemas"]
        self.assertIn("in", models["ParameterError"]["required"])
        self.assertNotIn("HTTPValidationError", models)
        for path in schema["paths"].values():
            for operation in path.values():
                self.assertIn("500", operation["responses"])
                for code, response in operation["responses"].items():
                    if int(code) < 400:
                        continue
                    content = response["content"]
                    self.assertEqual(set(content), {"application/problem+json"})
                    problem = content["application/problem+json"]
                    self.assertEqual(
                        problem["schema"]["$ref"], "#/components/schemas/Problem"
                    )
                    for example in problem["examples"].values():
                        self.assertEqual(example["value"]["status"], int(code))

    def test_user_id_bounds_match(self) -> None:
        models = app.openapi()["components"]["schemas"]
        user_id = models["User"]["properties"]["id"]
        owner_id = models["RawData"]["properties"]["user_id"]
        for key in ("type", "minimum", "maximum"):
            self.assertEqual(user_id.get(key), owner_id[key])

        for field in (
            user_id,
            owner_id,
            models["Receipt"]["properties"]["file_size_bytes"],
        ):
            self.assertEqual(field["maximum"], 2**63 - 1)

    def test_only_current_api_and_module_id_without_installation_route(self) -> None:
        schema = app.openapi()
        paths = schema["paths"]
        self.assertTrue(
            all(
                not name.startswith("/api/") or name.startswith("/api/dev0-2/")
                for name in paths
            )
        )
        self.assertFalse(
            any("installation_id" in name or "/processors/" in name for name in paths)
        )
        self.assertNotIn("/api/dev0-2/modules/{module_id}/access", paths)
        self.assertNotIn(
            "/api/dev0-2/raw-data/{raw_data_id}/processing/{processor_id}", paths
        )
        self.assertEqual(set(paths["/api/dev0-2/processing"]), {"get", "post"})
        self.assertEqual(
            set(paths["/api/dev0-2/users/me/module-grants/{module_id}"]),
            {"put", "delete"},
        )
        self.assertIn("/api/dev0-2/users/me/module-grants", paths)
        self.assertIn("/api/dev0-2/users/me/module-grants/{module_id}", paths)
        models = schema["components"]["schemas"]
        self.assertEqual(
            models["Revision"]["pattern"],
            "^[0-9a-f]{64}$",
        )
        self.assertEqual(
            models["RunRequest"]["properties"]["policy_revision"]["$ref"],
            "#/components/schemas/Revision",
        )
        self.assertNotIn("installation_id", models["AppCall"]["properties"])
        self.assertIn("rejection", models["RejectedTask"]["properties"])

    def test_admin_settings_are_complete_and_require_authentication(self) -> None:
        schema = app.openapi()
        settings = schema["paths"]["/api/dev0-2/admin/settings"]
        self.assertEqual(set(settings), {"get", "put"})
        ref = "#/components/schemas/AdminSettings"
        for operation in settings.values():
            self.assertTrue(operation["security"])
            responses = operation["responses"]
            self.assertTrue({"401", "403"} <= responses.keys())
            success = responses["200"]["content"]["application/json"]
            self.assertEqual(success["schema"]["$ref"], ref)
        put = settings["put"]
        self.assertTrue({"400", "413", "415", "422"} <= put["responses"].keys())
        self.assertTrue(put["requestBody"]["required"])
        body = put["requestBody"]["content"]["application/json"]
        self.assertEqual(body["schema"]["$ref"], ref)
        model = schema["components"]["schemas"]["AdminSettings"]
        fields = model["properties"]
        self.assertFalse(model["additionalProperties"])
        self.assertEqual(set(fields), set(model["required"]))
        self.assertEqual(
            set(fields), {"registration_enabled", "session_days", "max_upload_bytes"}
        )
        self.assertEqual(fields["registration_enabled"]["type"], "boolean")
        for name, upper in (("session_days", 3650), ("max_upload_bytes", 2**63 - 1)):
            self.assertEqual(fields[name]["type"], "integer")
            self.assertEqual(fields[name]["minimum"], 1)
            self.assertEqual(fields[name]["maximum"], upper)

    def test_personal_settings_are_separate_from_grants(self) -> None:
        schema = app.openapi()
        settings = schema["paths"]["/api/dev0-2/users/me/module-settings/{module_id}"]
        self.assertEqual(set(settings), {"get", "put"})
        for operation in settings.values():
            self.assertTrue(operation["security"])
            self.assertIn("409", operation["responses"])
        models = schema["components"]["schemas"]
        self.assertEqual(
            set(models["PersonalSettings"]["required"]),
            {"id", "settings_schema", "settings", "settings_revision"},
        )
        self.assertEqual(
            set(models["SettingsChange"]["required"]),
            {"settings", "base_settings_revision"},
        )
        for name in ("Available", "AppModule"):
            fields = models[name]["properties"]
            self.assertIn("has_settings", fields)
            self.assertFalse(
                {"settings_schema", "settings", "settings_revision"} & fields.keys()
            )
        for name in ("Grant", "AppGrant"):
            self.assertNotIn("has_settings", models[name]["properties"])

    def test_upload_and_download_contract(self) -> None:
        schema = app.openapi()
        item = "/api/dev0-2/raw-data/{raw_data_id}"
        upload = schema["paths"][item]["put"]
        self.assertTrue(upload["security"])
        body = upload["requestBody"]["content"]["multipart/form-data"]["schema"]
        self.assertEqual(set(body["required"]), {"metadata", "file"})
        capture = body["properties"]["metadata"]["contentSchema"]
        self.assertEqual(len(capture["required"]), 14)
        self.assertEqual(set(capture["properties"]), set(capture["required"]))
        for code in ("200", "201"):
            success = upload["responses"][code]["content"]["application/json"]
            self.assertEqual(success["schema"]["$ref"], "#/components/schemas/Receipt")
        download = schema["paths"][item + "/file"]["get"]
        self.assertEqual(set(download["responses"]["200"]["content"]), {"*/*"})
        fields = schema["components"]["schemas"]["RawData"]["properties"]
        self.assertEqual(fields["uploaded_at"]["format"], "date-time")
        self.assertNotIn(
            "content",
            schema["paths"]["/api/dev0-2/auth/logout"]["post"]["responses"]["204"],
        )

    def test_public_routes(self) -> None:
        for route in iter_route_contexts(app.routes):
            if (
                not isinstance(route.original_route, APIRoute)
                or not route.include_in_schema
            ):
                continue

            with self.subTest(methods=route.methods, path=route.path_format):
                self.assertTrue(any(tag.strip() for tag in route.tags), "缺少 tags")
                self.assertTrue((route.summary or "").strip(), "缺少 summary")
                self.assertTrue(
                    route.description.strip(), "缺少 description 或 docstring"
                )

                body = route.body_field
                if body and is_json(body.field_info.media_type):
                    # 多个参数时 FastAPI 会自动包装成模型，仍需检查原始声明。
                    for field in route.dependant.body_params or [body]:
                        self.assertTrue(
                            uses_model(field.field_info.annotation),
                            f"请求体 {field.name} 需要 Pydantic 模型",
                        )

                response = route.response_class
                if isinstance(response, DefaultPlaceholder):
                    response = response.value
                if is_json(response.media_type) and is_body_allowed_for_status_code(
                    route.status_code
                ):
                    self.assertTrue(
                        uses_model(route.response_model), "JSON 响应需要 Pydantic 模型"
                    )

                for status, extra in route.responses.items():
                    if "model" in extra or any(
                        is_json(m) for m in extra.get("content", {})
                    ):
                        self.assertTrue(
                            uses_model(extra.get("model")),
                            f"{status} 响应需要 Pydantic 模型",
                        )
