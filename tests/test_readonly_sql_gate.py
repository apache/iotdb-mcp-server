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
from iotdb_mcp_server.services.explain import (  # noqa: E402
    _normalize_and_validate_sql,
)
from iotdb_mcp_server.services.query import register_query_tools  # noqa: E402
from iotdb_mcp_server.services.sql_driver import (  # noqa: E402
    normalize_readonly_sql,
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
    def __init__(self, fields: list[str]) -> None:
        self._fields = fields

    def get_fields(self) -> list[str]:
        return self._fields


class FakeDataSet:
    def __init__(self) -> None:
        self._rows = [["row0"]]
        self._index = 0

    def get_column_names(self) -> list[str]:
        return ["s1"]

    def has_next(self) -> bool:
        return self._index < len(self._rows)

    def next(self) -> FakeRecord:
        row = self._rows[self._index]
        self._index += 1
        return FakeRecord(row)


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


def _config(tmp: str, dialect: str) -> Config:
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


class ReadOnlySqlGateTest(unittest.TestCase):
    def test_rejects_plain_select_into(self) -> None:
        with self.assertRaisesRegex(ValueError, "INTO"):
            normalize_readonly_sql(
                "SELECT s1 INTO root.lab.copy(s1) FROM root.lab.d1", "tree"
            )

    def test_rejects_tree_line_comment_hidden_into(self) -> None:
        with self.assertRaisesRegex(ValueError, "INTO"):
            normalize_readonly_sql(
                "SELECT s1 --1 INTO root.lab.copy(s1) FROM root.lab.d1", "tree"
            )

    def test_rejects_backslash_hidden_into(self) -> None:
        bs = chr(92)
        sql = (
            "SELECT REPLACE(s1, '" + bs + "', 'x') INTO root.lab.copy(s1)"
            " FROM root.lab.d1 WHERE s1 <> 'q'"
        )
        with self.assertRaisesRegex(ValueError, "INTO"):
            normalize_readonly_sql(sql, "tree")

    def test_rejects_date_literal_directly_followed_by_into(self) -> None:
        with self.assertRaisesRegex(ValueError, "INTO"):
            normalize_readonly_sql(
                "SELECT s1, s1 > 2020-01-01INTO root.lab.c1(s1, t) FROM root.lab.d1",
                "tree",
            )

    def test_rejects_exponent_literal_directly_followed_by_into(self) -> None:
        for literal in ("1e+0", "1e-5", "1e0"):
            with self.subTest(literal=literal):
                with self.assertRaisesRegex(ValueError, "INTO"):
                    normalize_readonly_sql(
                        f"SELECT s1 * {literal}INTO root.lab.c2(t1) FROM root.lab.d1",
                        "tree",
                    )

    def test_allows_numeric_literals_without_into(self) -> None:
        sql = "SELECT s1, s1 > 2020-01-01, s1 * 1e+0 FROM root.lab.d1"
        self.assertEqual(normalize_readonly_sql(sql, "tree"), sql)

    def test_allows_identifier_with_embedded_digits(self) -> None:
        sql = "SELECT s1INTO FROM root.lab.d1"
        self.assertEqual(normalize_readonly_sql(sql, "tree"), sql)

    def test_allows_quoted_literal_with_date_and_into(self) -> None:
        sql = "SELECT '2020-01-01INTO' FROM root.lab.d1"
        self.assertEqual(normalize_readonly_sql(sql, "tree"), sql)

    def test_table_line_comment_really_is_a_comment(self) -> None:
        normalized = normalize_readonly_sql(
            "SELECT s1 --1 INTO root.lab.copy(s1) FROM root.lab.d1", "table"
        )
        self.assertEqual(
            normalized, "SELECT s1 --1 INTO root.lab.copy(s1) FROM root.lab.d1"
        )

    def test_allows_quoted_into_identifier(self) -> None:
        self.assertEqual(
            normalize_readonly_sql("SELECT `into` FROM root.lab.d1", "tree"),
            "SELECT `into` FROM root.lab.d1",
        )

    def test_rejects_second_statement(self) -> None:
        with self.assertRaisesRegex(ValueError, "single SQL statement"):
            normalize_readonly_sql(
                "SELECT s1 FROM root.lab.d1; DROP DATABASE root.lab", "tree"
            )

    def test_explain_gate_rejects_wrapped_select_into(self) -> None:
        with self.assertRaisesRegex(ValueError, "INTO"):
            _normalize_and_validate_sql(
                "tree", "SELECT s1 INTO root.lab.copy(s1) FROM root.lab.d1", True
            )

    def test_explain_gate_rejects_date_hidden_select_into(self) -> None:
        with self.assertRaisesRegex(ValueError, "INTO"):
            _normalize_and_validate_sql(
                "tree",
                "SELECT s1, s1 > 2020-01-01INTO root.lab.copy(s1, t) FROM root.lab.d1",
                True,
            )

    def test_explain_gate_keeps_plain_select(self) -> None:
        explain_sql, _ = _normalize_and_validate_sql(
            "tree", "SELECT s1 FROM root.lab.d1", False
        )
        self.assertEqual(explain_sql, "EXPLAIN SELECT s1 FROM root.lab.d1")


class ReadOnlyQueryToolTest(unittest.TestCase):
    def test_select_query_refuses_select_into(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(tmp, "tree")
            fake_mcp = FakeMCP()
            register_query_tools(fake_mcp, cfg, logging.getLogger("test_query_gate"))
            pool = FakePool()

            with patch(
                "iotdb_mcp_server.services.query.tree_session_pool",
                return_value=(cfg, pool),
            ):
                with self.assertRaisesRegex(ValueError, "INTO"):
                    asyncio.run(
                        fake_mcp.tools["select_query"](
                            query_sql="SELECT s1 INTO root.lab.copy(s1) FROM root.lab.d1"
                        )
                    )

            self.assertEqual(pool.session.executed, [])

    def test_read_query_refuses_select_into(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = _config(tmp, "table")
            fake_mcp = FakeMCP()
            register_query_tools(fake_mcp, cfg, logging.getLogger("test_query_gate"))
            pool = FakePool()

            with patch(
                "iotdb_mcp_server.services.query.table_session_pool",
                return_value=(cfg, pool),
            ):
                with self.assertRaisesRegex(ValueError, "INTO"):
                    asyncio.run(
                        fake_mcp.tools["read_query"](
                            query_sql="SELECT s1 INTO lab.copy(s1) FROM lab.d1"
                        )
                    )

            self.assertEqual(pool.session.executed, [])


if __name__ == "__main__":
    unittest.main()
