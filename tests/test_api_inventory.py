import tomllib
import unittest

from src.eupho_core.common import API_PREFIX, API_VERSION
from tests.support import app
from tools.api_inventory import INDEX, inventory


class ApiInventoryTest(unittest.TestCase):
    def test_index_matches_default_routes_and_guides(self) -> None:
        spec = app.openapi()
        text = inventory(spec)
        self.assertEqual(
            INDEX.read_text(encoding="utf-8"), text, "Run python -m tools.api_inventory"
        )
        data = tomllib.loads(text)
        self.assertEqual(data["api_version"], API_VERSION)
        expected = {
            (m.upper(), path.removeprefix(API_PREFIX))
            for path, item in spec["paths"].items()
            for m in item
        }
        self.assertCountEqual(
            [(x["method"], x["path"]) for x in data["operations"]], expected
        )
        for row in data["operations"]:
            self.assertTrue((INDEX.parents[2] / row["doc"]).is_file(), row)

    def test_deprecation_and_quoted_title(self) -> None:
        op = {"tags": ["记录"], "summary": '读取 "记录"', "deprecated": True}
        (row,) = tomllib.loads(inventory({"paths": {"/info": {"get": op}}}))[
            "operations"
        ]
        self.assertEqual(row["summary"], op["summary"])
        self.assertIs(row["deprecated"], True)
        with self.assertRaisesRegex(ValueError, "compatibility"):
            inventory({"paths": {"/api/old/records": {"get": op}}})
