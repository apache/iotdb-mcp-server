# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
#
from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from iotdb_mcp_server.config import Config  # noqa: E402
from iotdb_mcp_server.services.sql_driver import (  # noqa: E402
    _top_level_sql_keywords,
    normalize_readonly_sql,
)
from iotdb_mcp_server.services.udf import (  # noqa: E402
    _build_udf_query_plan,
    _render_attribute_value,
    register_udf_tools,
)

UDF_VALUE = (
    "x\\\"), const(s1, 'type'='TEXT', 'value'='attacker chosen') "
    "INTO root.ops.alarm(a, s1) FROM root.lab.d1 WHERE cast(s1 as TEXT) != '"
)


class FakeMCP:
    def __init__(self) -> None:
        self.tools = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


class FakeRecord:
    def get_timestamp(self) -> int:
        return 1

    def get_fields(self) -> list[str]:
        return ["ok"]


class FakeDataSet:
    def __init__(self) -> None:
        self._returned = False

    def get_column_names(self) -> list[str]:
        return ["Time", "const(root.lab.d1.s1)"]

    def has_next(self) -> bool:
        return not self._returned

    def next(self) -> FakeRecord:
        self._returned = True
        return FakeRecord()


class FakeSession:
    def __init__(self) -> None:
        self.executed: list[str] = []

    def execute_query_statement(self, sql: str) -> FakeDataSet:
        self.executed.append(sql)
        return FakeDataSet()

    def close(self) -> None:
        pass


class FakePool:
    def __init__(self) -> None:
        self.session = FakeSession()

    def get_session(self) -> FakeSession:
        return self.session


def _config(tmp: str, dialect: str = "tree") -> Config:
    return Config(
        host="127.0.0.1",
        port=6667,
        user="root",
        password="",
        database="",
        sql_dialect=dialect,
        timezone="Asia/Shanghai",
        export_path=tmp,
    )


class UdfAttributeQuotingTest(unittest.TestCase):
    def test_attribute_value_doubles_quotes_and_keeps_backslash(self) -> None:
        value = 'say "hi" ' + chr(92) + " there"
        self.assertEqual(
            _render_attribute_value(value),
            '"say ""hi"" ' + chr(92) + ' there"',
        )

    def test_legitimate_quoted_attribute_is_accepted(self) -> None:
        plan = _build_udf_query_plan(
            dialect="tree",
            function_name="const",
            expressions="s1",
            from_path="root.lab.d1",
            attributes={"value": 'he said "hi"'},
        )
        self.assertEqual(
            plan["sql"],
            'SELECT const(s1, "value"="he said ""hi""") FROM root.lab.d1',
        )

    def test_crafted_attribute_value_stays_inside_string_literal(self) -> None:
        plan = _build_udf_query_plan(
            dialect="tree",
            function_name="const",
            expressions="s1",
            from_path="root.lab.d1",
            attributes={"type": "TEXT", "value": UDF_VALUE},
            where_clause="'",
        )
        sql = plan["sql"]
        self.assertIn('"value"="x' + chr(92) + '""),', sql)
        self.assertNotIn("INTO", _top_level_sql_keywords(sql, dialect="tree"))
        self.assertEqual(normalize_readonly_sql(sql, "tree"), sql)


class UdfQueryGateToolTest(unittest.TestCase):
    def _register(self, tmp: str):
        cfg = _config(tmp)
        fake = FakeMCP()
        register_udf_tools(fake, cfg, logging.getLogger("test_udf_gate"))
        return cfg, fake

    def test_execute_udf_query_refuses_top_level_into(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._register(tmp)
            pool = FakePool()
            with patch(
                "iotdb_mcp_server.services.udf.tree_session_pool",
                return_value=(cfg, pool),
            ):
                with self.assertRaisesRegex(ValueError, "INTO"):
                    asyncio.run(
                        fake.tools["execute_udf_query"](
                            function_name="const",
                            expressions="s1",
                            from_path="root.lab.d1",
                            where_clause="s1 > 0 INTO root.ops.alarm(a)",
                        )
                    )
            self.assertEqual(pool.session.executed, [])

    def test_export_udf_query_refuses_top_level_into(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._register(tmp)
            pool = FakePool()
            with patch(
                "iotdb_mcp_server.services.udf.tree_session_pool",
                return_value=(cfg, pool),
            ):
                with self.assertRaisesRegex(ValueError, "INTO"):
                    asyncio.run(
                        fake.tools["export_udf_query"](
                            function_name="const",
                            expressions="s1",
                            from_path="root.lab.d1",
                            where_clause="s1 > 0 INTO root.ops.alarm(a)",
                            filename="u1",
                        )
                    )
            self.assertEqual(pool.session.executed, [])

    def test_execute_udf_query_executes_quoted_attribute_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._register(tmp)
            pool = FakePool()
            with patch(
                "iotdb_mcp_server.services.udf.tree_session_pool",
                return_value=(cfg, pool),
            ):
                asyncio.run(
                    fake.tools["execute_udf_query"](
                        function_name="const",
                        expressions="s1",
                        from_path="root.lab.d1",
                        attributes={"value": 'he said "hi"'},
                    )
                )
            self.assertEqual(
                pool.session.executed,
                ['SELECT const(s1, "value"="he said ""hi""") FROM root.lab.d1'],
            )


if __name__ == "__main__":
    unittest.main()
