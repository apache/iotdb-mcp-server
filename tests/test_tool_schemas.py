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

from fastmcp import FastMCP

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from iotdb_mcp_server.config import Config  # noqa: E402
from iotdb_mcp_server.services.query import register_query_tools  # noqa: E402


class ToolSchemaTest(unittest.TestCase):
    def test_none_defaults_accept_null(self) -> None:
        """A parameter that defaults to None must allow null in its schema.

        Otherwise the schema advertises "default": null on a non-null type,
        and a client that sends that value explicitly is rejected before the
        tool runs.
        """
        with tempfile.TemporaryDirectory() as directory:
            config = Config(
                host="127.0.0.1",
                port=6667,
                user="root",
                password="",
                database="test",
                sql_dialect="table",
                timezone="+00:00",
                export_path=directory,
            )
            mcp = FastMCP("test")
            register_query_tools(mcp, config, logging.getLogger(__name__))
            # FastMCP 2.8.1 (the declared minimum) has get_tools(), which
            # returns a dict; later releases add list_tools().
            if hasattr(mcp, "list_tools"):
                tools = asyncio.run(mcp.list_tools())
            else:
                tools = list(asyncio.run(mcp.get_tools()).values())

        bad = []
        for tool in tools:
            for name, prop in tool.parameters.get("properties", {}).items():
                if "default" in prop and prop["default"] is None:
                    types = [prop.get("type")] + [
                        branch.get("type") for branch in prop.get("anyOf", [])
                    ]
                    if "null" not in types:
                        bad.append(f"{tool.name}.{name}")
        self.assertEqual(bad, [])


if __name__ == "__main__":
    unittest.main()
