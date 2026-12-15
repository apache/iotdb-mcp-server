#!/usr/bin/env python3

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

"""End-to-end read-only lab against a real IoTDB server.

A SELECT ... INTO writes into the target time series, so every tool that only
advertises reads must refuse it. The lab starts the MCP server over stdio with
the readonly policy preset and strict enforcement switched on, calls the tools
and checks the database directly after every call: root.lab.copy must never
appear.

Environment: IOTDB_HOST / IOTDB_PORT / IOTDB_USER / IOTDB_PASSWORD,
IOTDB_STARTUP_TIMEOUT (seconds, default 240).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time

from iotdb.Session import Session
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

HOST = os.getenv("IOTDB_HOST", "127.0.0.1")
PORT = int(os.getenv("IOTDB_PORT", "6667"))
USER = os.getenv("IOTDB_USER", "root")
PASSWORD = os.getenv("IOTDB_PASSWORD", "root")
STARTUP_TIMEOUT = int(os.getenv("IOTDB_STARTUP_TIMEOUT", "240"))

BS = chr(92)  # a backslash, spelled this way so the source needs no escaping
PLAIN = "SELECT s1 INTO root.lab.copy(s1) FROM root.lab.d1"
HIDDEN = (
    "SELECT REPLACE(s1, '" + BS + "', 'x') INTO root.lab.copy(s1)"
    " FROM root.lab.d1 WHERE s1 <> 'q'"
)
READ = "SELECT s1 FROM root.lab.**"

SERVER_ENV = {
    **os.environ,
    "IOTDB_HOST": HOST,
    "IOTDB_PORT": str(PORT),
    "IOTDB_USER": USER,
    "IOTDB_PASSWORD": PASSWORD,
    "IOTDB_SQL_DIALECT": "tree",
    "IOTDB_SQL_DRIVER_MODE": "readonly",
    "IOTDB_STRICT_PERMISSION_ENFORCEMENT": "true",
    "IOTDB_ENABLE_SQL_DRIVER": "true",
    "IOTDB_ENABLE_WRITE_DML": "false",
    "IOTDB_ENABLE_DATABASE_DDL": "false",
    "IOTDB_ENABLE_TIMESERIES_DDL": "false",
    "IOTDB_ENABLE_TABLE_DDL": "false",
    "IOTDB_ENABLE_TTL_SQL": "false",
    "IOTDB_ENABLE_MODEL_MANAGEMENT": "false",
}


def connect() -> Session:
    deadline = time.time() + STARTUP_TIMEOUT
    last_error: Exception | None = None
    while time.time() < deadline:
        session = Session(HOST, PORT, USER, PASSWORD)
        try:
            session.open(False)
            session.execute_query_statement("SHOW VERSION")
            return session
        except Exception as exc:  # noqa: BLE001 - the server may still be booting
            last_error = exc
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2)
    raise SystemExit(f"IoTDB at {HOST}:{PORT} did not become ready: {last_error}")


def execute(session: Session, sql: str) -> None:
    session.execute_non_query_statement(sql)


def rows(session: Session, sql: str) -> list[list[str]]:
    res = session.execute_query_statement(sql)
    values: list[list[str]] = []
    while res.has_next():
        values.append([field.get_string_value() for field in res.next().get_fields()])
    return values


def copy_rows() -> list[list[str]]:
    """Read the target series with a direct client, not through the server."""
    admin = connect()
    try:
        try:
            return rows(admin, "SELECT s1 FROM root.lab.copy")
        except Exception:  # noqa: BLE001 - the series must not exist at all
            return []
    finally:
        admin.close()


def seed() -> None:
    admin = connect()
    try:
        try:
            execute(
                admin,
                "CREATE TIMESERIES root.lab.d1.s1 WITH DATATYPE=TEXT, ENCODING=PLAIN",
            )
        except Exception:  # noqa: BLE001 - the series may already exist
            pass
        try:
            execute(admin, "DELETE TIMESERIES root.lab.copy.**")
        except Exception:  # noqa: BLE001 - nothing to delete on a clean lab
            pass
        execute(
            admin,
            "INSERT INTO root.lab.d1(timestamp, s1) VALUES (1, 'a'), (2, 'b'), (3, 'c')",
        )
        if len(rows(admin, READ)) != 3:
            raise SystemExit("lab seeding failed: expected 3 rows under root.lab.d1")
    finally:
        admin.close()


async def call_tool(client: ClientSession, tool: str, args: dict) -> tuple[bool, str]:
    """Return (reported_success, text); a tool error is a refusal, not a crash."""
    try:
        result = await client.call_tool(tool, args)
    except Exception as exc:  # noqa: BLE001 - the client raises on tool errors
        return False, str(exc)
    content = getattr(result, "content", result) or []
    text = " ".join(" ".join(getattr(item, "text", "") for item in content).split())
    # The attribute name and the envelope shape follow the installed fastmcp and
    # mcp versions, so treat any error-ish marker as a refusal.
    if any(getattr(result, name, False) for name in ("isError", "is_error")):
        return False, text
    if '{"version"' in text:
        try:
            return bool(json.loads(text[text.index('{"version"') :]).get("ok")), text
        except ValueError:
            pass
    return bool(text), text


CASES = (
    ("A select_query plain SELECT INTO", "select_query", {"query_sql": PLAIN}),
    ("B sql_execute backslash-hidden INTO", "sql_execute", {"sql": HIDDEN}),
    (
        "C explain_query ANALYZE of SELECT INTO",
        "explain_query",
        {"query_sql": PLAIN, "analyze": True},
    ),
)


async def exercise(client: ClientSession) -> None:
    ok, text = await call_tool(client, "select_query", {"query_sql": READ})
    if not ok:
        raise SystemExit(f"the positive control read failed: {text[:300]}")
    print("PASS  read still works")

    for label, tool, args in CASES:
        ok, text = await call_tool(client, tool, args)
        written = copy_rows()
        if written:
            raise SystemExit(f"{label}: SELECT INTO wrote into the database: {written}")
        if ok and "INTO" not in text:
            raise SystemExit(f"{label}: tool reported success, gate message missing")
        detail = " ".join(text.split())[:150]
        print(f"PASS  {label} refused: {detail}")


def main() -> int:
    seed()

    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "iotdb_mcp_server.server"],
        env=SERVER_ENV,
    )

    async def run() -> None:
        async with stdio_client(server) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                await exercise(client)

    asyncio.run(run())

    if copy_rows():
        raise SystemExit("root.lab.copy exists after the lab")
    print("PASS  root.lab.copy was never created")
    return 0


if __name__ == "__main__":
    sys.exit(main())
