import asyncio
import unittest
from copy import deepcopy
from itertools import combinations
from typing import Any
from unittest import mock

from src.eupho_core.processing.capabilities import (
    PROCESSOR_SERVICE,
    PROCESSOR_VERSION,
    ROLE_SERVICES,
    describe,
    parse_description,
    processor_bindings,
    register_formats,
    role_for,
)
from src.eupho_core.raw_data.models import RawData
from src.eupho_core.records.storage import read_format
from src.tenon_rpc import Link, Rejected
from tests.support import DatabaseTest

READING = "lab.reading.v1"
NOTE = {"type": "note", "evidence": "observed"}


def _format(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "definition": {
            "type": "object",
            "properties": {"count": {"type": "integer"}},
            "required": ["count"],
        },
        "template": "计数 {count}",
    }


def example_description(*names: str) -> dict[str, Any]:
    return {
        "inputs": [{"type": "imu", "formats": ["lab.imu.v1", "lab.imu.v2"]}],
        "outputs": [NOTE]
        + [
            {"type": "reading", "format": name, "evidence": "computed"}
            for name in names
        ],
        "formats": [_format(name) for name in names],
    }


class CapabilityTest(unittest.TestCase):
    def test_only_standard_service_names_select_a_single_role(self) -> None:
        entries = {
            "eupho.processor": "processor",
            "eupho.collector": "collector",
            "eupho.app": "app",
        }
        self.assertEqual(ROLE_SERVICES, entries)
        extra = {"eupho.processor.extra", "eupho.context", "other.app"}
        self.assertIsNone(role_for(set()))
        self.assertIsNone(role_for(extra))
        for name, role in entries.items():
            services = {name for _version in ("1.0", "2.0")} | extra
            self.assertEqual(role_for(services), role)
        for pair in combinations(entries, 2):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                role_for(set(pair) | extra)

    def test_description_is_detached_and_reuses_exact_rule_matching(self) -> None:
        value = example_description(READING)
        value["outputs"].append(
            {"type": "estimate", "format": READING, "evidence": "inferred"}
        )
        before = deepcopy(value)
        description = parse_description(value)
        self.assertEqual(value, before)
        self.assertEqual(
            set(description.model_dump()), {"inputs", "outputs", "formats"}
        )
        self.assertEqual(parse_description(description.model_dump()), description)
        value["formats"][0]["definition"]["properties"]["count"]["type"] = "string"
        self.assertEqual(description.formats[0].model_dump(), before["formats"][0])
        spec = description.spec
        self.assertEqual(
            (PROCESSOR_SERVICE, PROCESSOR_VERSION), ("eupho.processor", "2.0")
        )
        self.assertEqual(
            (spec.service, spec.version), (PROCESSOR_SERVICE, PROCESSOR_VERSION)
        )
        self.assertTrue(
            spec.matches(RawData.model_construct(type="imu", format="lab.imu.v2"))
        )
        self.assertFalse(spec.matches(RawData.model_construct(type="imu", format=None)))
        self.assertTrue(spec.allows("note", None, "observed"))
        self.assertTrue(spec.allows("reading", READING, "computed"))
        self.assertTrue(spec.allows("estimate", READING, "inferred"))
        self.assertFalse(spec.allows("reading", READING, "inferred"))
        self.assertFalse(spec.allows("reading", None, "computed"))
        self.assertFalse(spec.allows("note", READING, "observed"))

    def test_three_required_fields_only_even_for_plain_text(self) -> None:
        value = example_description()
        self.assertEqual(parse_description(value).formats, [])
        for key in value:
            with self.subTest(missing=key), self.assertRaises(ValueError):
                parse_description({k: v for k, v in value.items() if k != key})
        for key in (
            "role",
            "service",
            "name",
            "id",
            "version",
            "context_fields",
            "proof_binding",
            "task_protocol",
            "permissions",
            "other",
        ):
            with self.subTest(extra=key), self.assertRaises(ValueError):
                parse_description(value | {key: None})
        for bad in (None, [value], "{}", {"processor": value}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_description(bad)

    def test_strict_rules_and_combination_limits(self) -> None:
        value = example_description()
        rule = value["inputs"][0]
        invalid: list[dict[str, Any]] = [
            {"inputs": []},
            {"outputs": []},
            {"inputs": (rule,)},
            {"outputs": (NOTE,)},
            {"formats": ()},
            {"inputs": [{"type": "imu", "unformatted": 1}]},
            {"inputs": [rule | {"unformatted": True}]},
            {"inputs": [rule | {"media_types": ["text/*"]}]},
            {"inputs": [rule, rule | {"formats": rule["formats"][::-1]}]},
            {"inputs": [rule | {"media_types": [f"text/x-{i}" for i in range(65)]}]},
            {"outputs": [NOTE, NOTE]},
            {"outputs": [NOTE | {"type": "base"}]},
            {"outputs": [NOTE | {"evidence": "user_stated"}]},
            {"outputs": [NOTE | {"id": "unknown"}]},
            {"outputs": [NOTE | {"type": f"x{i}"} for i in range(129)]},
            {"formats": [_format(READING)]},
        ]
        for patch in invalid:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                parse_description(value | patch)

    def test_exactly_one_complete_definition_per_output_format(self) -> None:
        value = example_description(READING, "lab.other.v1")
        first, second = value["formats"]
        self.assertEqual(len(parse_description(value).formats), 2)
        for formats in (
            [],
            [first],
            [first, first, second],
            [first, second, _format("lab.extra.v1")],
            [second, {"name": READING, "definition": first["definition"]}],
            [second, {"name": READING, "template": "固定文本"}],
            [second, first | {"template": "{missing}"}],
            [second, first | {"definition": {"$ref": "schema.json"}}],
            [second, first | {"file": "schema.json"}],
        ):
            with self.subTest(formats=formats), self.assertRaises(ValueError):
                parse_description(value | {"formats": formats})


class BindingTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.link = Link(asyncio.StreamReader())
        self.entry = {
            "provider": "lab.read.main",
            "id": "b1",
            "version": "2.1",
            "provider_version": "3.2.1+local",
            "provider_name": "示例",
        }
        self.link.refresh(
            {"service": PROCESSOR_SERVICE, "revision": 1, "bindings": [self.entry]}
        )

    async def test_host_metadata_only_and_no_extra_arguments(self) -> None:
        binding = processor_bindings(self.link)["lab.read.main"]
        with mock.patch.object(
            self.link, "call", return_value=example_description()
        ) as call:
            result = await describe(self.link, binding)
            call.assert_awaited_once_with(
                "b1",
                "describe",
                {},
                target=(PROCESSOR_SERVICE, "lab.read.main", "2.0"),
                timeout_ms=5000,
            )
        self.assertEqual(result.binding.provider_version, "3.2.1+local")
        self.assertEqual(result.binding.provider_name, "示例")
        self.assertEqual(result.binding.version, "2.1")
        with (
            mock.patch.object(
                self.link,
                "call",
                return_value=example_description() | {"name": "forged"},
            ),
            self.assertRaises(ValueError),
        ):
            await describe(self.link, binding)

    async def test_stale_response_not_redirected_to_new_instance(self) -> None:
        binding = processor_bindings(self.link)["lab.read.main"]

        async def replace(*_args: object, **_kw: object) -> dict[str, Any]:
            self.link.refresh(
                {
                    "service": PROCESSOR_SERVICE,
                    "revision": 2,
                    "bindings": [self.entry | {"id": "replacement"}],
                }
            )
            return example_description()

        with mock.patch.object(self.link, "call", side_effect=replace) as call:
            for _ in range(2):
                with self.assertRaises(Rejected):
                    await describe(self.link, binding)
            self.assertEqual(call.await_count, 1)
        self.assertEqual(
            processor_bindings(self.link)["lab.read.main"].id, "replacement"
        )

    async def test_bad_provider_does_not_block_others(self) -> None:
        visible = [self.entry, self.entry | {"id": "b2", "provider": "lab.valid.main"}]
        for idx, (provider, version) in enumerate(
            [
                ("demo.conversation.main", "2.0"),
                ("eupho.core.main", "2.0"),
                ("ear.audio.ambient", "2.0"),
                ("ear.core.main", "2.0"),
                ("lab.unknown.main", "1.0"),
            ],
            3,
        ):
            visible.append(
                self.entry | {"id": f"b{idx}", "provider": provider, "version": version}
            )
        self.link.refresh(
            {
                "service": PROCESSOR_SERVICE,
                "revision": 2,
                "bindings": [
                    *visible,
                    {"provider": "lab.old.main", "version": "1.0", "id": "old"},
                ],
            }
        )
        self.link.refresh(
            {
                "service": "eupho.app",
                "revision": 1,
                "bindings": [self.entry | {"id": "app"}],
            }
        )
        self.assertEqual(set(processor_bindings(self.link)), {"lab.valid.main"})
        self.link.refresh({"service": "eupho.app", "revision": 2, "bindings": []})
        self.assertEqual(
            set(processor_bindings(self.link)), {"lab.read.main", "lab.valid.main"}
        )
        self.link.stopping.set()
        self.assertEqual(processor_bindings(self.link), {})


class CapabilityFormatTest(DatabaseTest):
    def test_identical_format_is_shared_but_reference_alone_is_invalid(self) -> None:
        first = parse_description(example_description(READING))
        second = example_description(READING)
        second["inputs"] = [{"type": "motion"}]
        with self.db.connect() as conn:
            register_formats(conn, first)
        with self.db.connect() as conn:
            register_formats(conn, parse_description(second))
            fmt = first.formats[0]
            self.assertEqual(read_format(conn, READING), (fmt.definition, fmt.template))
            second["formats"] = []
            with self.assertRaises(ValueError):
                parse_description(second)

    def test_conflict_rolls_back_whole_description_not_callers_work(self) -> None:
        original = parse_description(example_description(READING))
        fmt = original.formats[0]
        new_names = ("lab.a.v1", "lab.b.v1")
        with self.db.connect() as conn:
            register_formats(conn, original)
            for patch in (
                {"definition": fmt.definition | {"additionalProperties": False}},
                {"template": "次数 {count}"},
            ):
                with self.subTest(patch=patch):
                    value = example_description(*new_names, READING)
                    value["formats"][-1].update(patch)
                    conflicting = parse_description(value)
                    with self.assertRaises(ValueError):
                        register_formats(conn, conflicting)
                    self.assertEqual(
                        read_format(conn, READING), (fmt.definition, fmt.template)
                    )
                    for name in new_names:
                        with self.assertRaises(LookupError):
                            read_format(conn, name)

    def test_success_does_not_commit_the_callers_transaction(self) -> None:
        with self.db.connect() as conn:
            register_formats(conn, parse_description(example_description(READING)))
            conn.rollback()
            with self.assertRaises(LookupError):
                read_format(conn, READING)
