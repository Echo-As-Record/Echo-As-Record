"""显式只读日期列表不能偷带写方法、编辑操作或个人设置。"""

from copy import deepcopy
from pathlib import Path
from unittest import TestCase

from src.eupho_core.gateway.ui import (
    Invalid,
    Object,
    read_json,
    validate_output,
    validate_page,
    validate_pages,
)


class ReadOnlyTest(TestCase):
    def setUp(self) -> None:
        self.page: Object = read_json(
            Path(__file__).parent / "fixtures/app/probe.page.json"
        )
        calls = self.page["calls"]
        self.save = calls.pop("save")
        calls.pop("generate")
        self.page["document"].pop("generation")
        self.page["actions"] = []
        self.page["requires"] = ["dated_list", "readonly_list"]
        self.listing: Object = self.page["content"][0]["content"][0]
        self.listing.update(bind="data.load.sample.samples", operations=[], edit=[])
        self.export: Object = {
            "service": "lab.probe",
            "version": "1.0",
            "methods": ["scan", "get"],
            "slots": {"scan": "index", "get": "load"},
        }

    def test_only_index_and_load(self) -> None:
        validate_pages({"default": self.page}, [self.export])
        self.page["calls"]["save"] = self.save
        self.export["methods"].append("mark")
        self.export["slots"]["mark"] = "save"
        with self.assertRaises(Invalid):
            validate_pages({"default": self.page}, [self.export])

    def test_no_implicit_edit_or_foreign_source(self) -> None:
        for change in (
            {"operations": ["remove"]},
            {"bind": "draft.samples"},
            {"bind": "data.load.other.samples"},
            {"read": self.listing["read"] * 2},
        ):
            page = deepcopy(self.page)
            page["content"][0]["content"][0].update(change)
            with self.subTest(change=change), self.assertRaises(Invalid):
                validate_page(page, {"exports": [self.export]})
        with self.assertRaises(Invalid):
            validate_pages(
                {"default": self.page | {"requires": ["dated_list"]}}, [self.export]
            )

    def test_controlled_fields_are_not_business_output(self) -> None:
        for field in (
            "settings",
            "settings_revision",
            "base_settings_revision",
            "settings_schema",
        ):
            with self.subTest(field=field), self.assertRaises(Invalid):
                validate_output({"nested": {field: "x"}})
