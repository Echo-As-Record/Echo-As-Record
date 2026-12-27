import json
import unittest
from copy import deepcopy

from pydantic import JsonValue

from src.eupho_core.records.formats import render_content, validate_format


def _schema(**field: JsonValue) -> dict[str, JsonValue]:
    return {
        "type": "object",
        "properties": {"x": field},
        "required": ["x"],
        "additionalProperties": False,
    }


class RecordFormatTest(unittest.TestCase):
    def test_render_is_pure_and_does_not_evaluate_inserted_text(self) -> None:
        schema: dict[str, JsonValue] = {
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "title": "合成样例",
            "description": "字段替换",
            "properties": {
                "姓名": {"type": "string"},
                "n": {"type": "integer"},
                "ok": {"type": "boolean"},
                "rate": {"type": "number"},
            },
            "required": ["姓名", "n", "ok", "rate"],
        }
        data: dict[str, JsonValue] = {"姓名": "{n}", "n": 3, "ok": True, "rate": 0.5}
        before = deepcopy((schema, data))
        template = "{姓名} / {n} / {ok} / {rate} / {姓名}"
        validate_format(schema, template)
        self.assertEqual(
            render_content(schema, template, data), "{n} / 3 / true / 0.5 / {n}"
        )
        self.assertEqual((schema, data), before)

    def test_nested_array_and_closed_objects(self) -> None:
        schema = _schema(
            type="array",
            items=_schema(type="integer", minimum=0, maximum=3),
            minItems=1,
            maxItems=2,
        )
        self.assertEqual(
            render_content(schema, "采样", {"x": [{"x": 0}, {"x": 3.0}]}), "采样"
        )
        invalid: list[JsonValue] = [
            None,
            {},
            [],
            [{}],
            [{"x": 0, "other": 1}],
            [{"x": 1}, {"x": 1}, {"x": 1}],
        ]
        invalid.extend([{"x": n}] for n in (True, -1, 4, 1.1, "1"))
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                render_content(schema, "采样", {"x": value})

    def test_scalar_constraints(self) -> None:
        notes = _schema(type="string", minLength=1, maxLength=2, enum=["北京", "云"])
        self.assertEqual(render_content(notes, "{x}", {"x": "北京"}), "北京")
        for schema, value in (
            (notes, "海"),
            (_schema(type="string", minLength=2), "人"),
            (_schema(type="string", maxLength=1), "北京"),
            (_schema(type="boolean"), 1),
            (_schema(type="number"), False),
            (_schema(type="integer", enum=[1]), True),
            (_schema(type="number", minimum=0.1), 0),
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                render_content(schema, "{x}", {"x": value})

    def test_reject_malformed_or_unsupported_schema_even_before_data(self) -> None:
        text = _schema(type="string")
        invalid: list[dict[str, JsonValue]] = [
            {},
            {"type": "string"},
            {**text, "$schema": "other"},
            {**text, "$ref": "https://example.invalid"},
            {**text, "required": ["x", "x"]},
            {**text, "required": ["y"]},
            {**text, "additionalProperties": 1},
            {**text, "title": []},
            _schema(type="array"),
            _schema(type="array", items={"$ref": "#/self"}),
            _schema(type="string", pattern=".*"),
            _schema(type="string", minLength=True),
            _schema(type="string", maxLength=-1),
            _schema(type="integer", minimum=2, maximum=1),
            _schema(type="number", maximum=float("inf")),
            _schema(type="number", enum=[1, 1.0]),
            _schema(type="boolean", enum=[0]),
            _schema(type="integer", enum=[]),
            _schema(type="string", enum=[{}]),
            _schema(type="string", description="\0"),
        ]
        for schema in invalid:
            with self.subTest(schema=schema), self.assertRaises(ValueError):
                validate_format(schema, "示例")

    def test_only_declared_required_top_level_scalars(self) -> None:
        schema = _schema(type="string")
        for template in (
            "",
            " \n",
            "{missing}",
            "{{x}}",
            "{x.name}",
            "{x!r}",
            "{x:>2}",
            "{x[0]}",
            "{}",
            "}",
            "{",
            "\0",
        ):
            with self.subTest(template=template), self.assertRaises(ValueError):
                validate_format(schema, template)
        optional: dict[str, JsonValue] = {**schema, "required": []}
        for invalid in (
            optional,
            _schema(type="object"),
            _schema(type="array", items={"type": "integer"}),
        ):
            with self.assertRaises(ValueError):
                validate_format(invalid, "{x}")
        invalid_data: list[dict[str, JsonValue]] = [
            {},
            {"x": "a", "extra": "b"},
            {"x": "\t"},
        ]
        for data in invalid_data:
            with self.assertRaises(ValueError):
                render_content(schema, "{x}", data)

    def test_utf8_template_and_content_limits(self) -> None:
        schema = _schema(type="string")
        size = len(json.dumps(schema, separators=(",", ":")).encode())
        text = "a" * (65536 - size)
        validate_format(schema, text)
        with self.assertRaises(ValueError):
            validate_format(schema, text + "b")
        value = "汉" * 21845 + "x"
        self.assertEqual(render_content(schema, "{x}", {"x": value}), value)
        for template in ("{x}!", "{x}" * 20000):
            with self.assertRaises(ValueError):
                render_content(schema, template, {"x": value})

    def test_data_budget_and_extra_fields(self) -> None:
        schema: dict[str, JsonValue] = {"type": "object"}
        value = "a" * (256 * 1024 - len('{"x":""}'))
        self.assertEqual(render_content(schema, "记录", {"x": value}), "记录")
        for bad in (value + "a", "\0", "\ud800", float("inf"), float("nan")):
            with self.assertRaises(ValueError):
                render_content(schema, "记录", {"x": bad})
        with self.assertRaises(ValueError):
            render_content(schema, "记录", {"bad\0key": 1})

    def test_depth_limit_and_cycles(self) -> None:
        schema: dict[str, JsonValue] = {"type": "object"}
        child: JsonValue = 0
        for _ in range(15):
            child = [child]
        self.assertEqual(render_content(schema, "记录", {"x": child}), "记录")
        with self.assertRaises(ValueError):
            render_content(schema, "记录", {"x": [child]})
        cyclic: dict[str, JsonValue] = {"type": "object"}
        cyclic["properties"] = {"x": cyclic}
        with self.assertRaises(ValueError):
            validate_format(cyclic, "记录")
