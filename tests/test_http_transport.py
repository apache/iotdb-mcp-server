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
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import httpx
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from starlette.middleware import Middleware
from starlette.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from iotdb_mcp_server.transport import HttpAccessGuard  # noqa: E402

INITIALIZE_BODY = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "iotdb-mcp-test", "version": "0.1"},
    },
}
BASE_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
}


def build_app(token: str | None = None):
    mcp = FastMCP("iotdb_mcp_http_test")
    return mcp.http_app(
        path="/mcp",
        middleware=[Middleware(HttpAccessGuard, token=token)],
    )


def free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class HttpAccessGuardInProcessTest(unittest.TestCase):
    def setUp(self) -> None:
        # TestClient restarts the app per request; sse-starlette logs a harmless
        # cross-event-loop error while tearing down its exit listener.
        self._logger = logging.getLogger("mcp.server.streamable_http")
        self._previous_level = self._logger.level
        self._logger.setLevel(logging.CRITICAL)

    def tearDown(self) -> None:
        self._logger.setLevel(self._previous_level)

    def test_without_token_allows_loopback_or_absent_origin_and_rejects_other_origins(self) -> None:
        app = build_app()
        with TestClient(app) as client:
            plain = client.post("/mcp/", json=INITIALIZE_BODY, headers=BASE_HEADERS)
            self.assertEqual(plain.status_code, 200)

            evil = client.post(
                "/mcp/",
                json=INITIALIZE_BODY,
                headers={**BASE_HEADERS, "Origin": "http://evil.example"},
            )
            self.assertEqual(evil.status_code, 403)
            self.assertEqual(evil.json(), {"error": "forbidden_origin"})

            local = client.post(
                "/mcp/",
                json=INITIALIZE_BODY,
                headers={**BASE_HEADERS, "Origin": "http://localhost:6274"},
            )
            self.assertEqual(local.status_code, 200)

    def test_with_token_requires_matching_bearer(self) -> None:
        app = build_app(token="test-token")
        with TestClient(app) as client:
            missing = client.post("/mcp/", json=INITIALIZE_BODY, headers=BASE_HEADERS)
            self.assertEqual(missing.status_code, 401)
            self.assertEqual(missing.headers.get("www-authenticate"), "Bearer")
            self.assertEqual(missing.json(), {"error": "unauthorized"})

            wrong = client.post(
                "/mcp/",
                json=INITIALIZE_BODY,
                headers={**BASE_HEADERS, "Authorization": "Bearer wrong-token"},
            )
            self.assertEqual(wrong.status_code, 401)

            correct = client.post(
                "/mcp/",
                json=INITIALIZE_BODY,
                headers={**BASE_HEADERS, "Authorization": "Bearer test-token"},
            )
            self.assertEqual(correct.status_code, 200)


class StreamableHttpSmokeTest(unittest.TestCase):
    def test_real_port_server_lists_tools_and_requires_token(self) -> None:
        token = "smoke-test-token"
        port = free_loopback_port()
        with tempfile.TemporaryDirectory() as home:
            env = {
                "PATH": os.environ.get("PATH", ""),
                "PYTHONPATH": str(ROOT / "src"),
                "HOME": home,
                "IOTDB_MCP_HTTP_TOKEN": token,
            }
            stderr_path = Path(home) / "server.log"
            with open(stderr_path, "wb") as stderr_file:
                proc = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "iotdb_mcp_server.server",
                        "--mcp-transport",
                        "streamable-http",
                        "--mcp-http-port",
                        str(port),
                    ],
                    cwd=str(ROOT),
                    env=env,
                    stdout=subprocess.DEVNULL,
                    stderr=stderr_file,
                )
            try:
                self._wait_for_port(port, proc, stderr_path)
                tool_names = asyncio.run(self._list_tool_names(port, token))
                self.assertIn("get_iotdb_session_policy", tool_names)

                unauthorized = httpx.post(
                    f"http://127.0.0.1:{port}/mcp/",
                    json=INITIALIZE_BODY,
                    headers=BASE_HEADERS,
                    timeout=5.0,
                )
                self.assertEqual(unauthorized.status_code, 401)
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=10)

    def _wait_for_port(
        self, port: int, proc: subprocess.Popen[bytes], stderr_path: Path
    ) -> None:
        deadline = time.monotonic() + 15
        last_error: OSError | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                stderr = stderr_path.read_text(encoding="utf-8", errors="replace")
                self.fail(
                    f"server exited early with code {proc.returncode}: "
                    f"{stderr}"
                )
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    return
            except OSError as exc:
                last_error = exc
                time.sleep(0.1)
        self.fail(f"server did not listen on port {port} within 15s: {last_error}")

    async def _list_tool_names(self, port: int, token: str) -> list[str]:
        transport = StreamableHttpTransport(
            f"http://127.0.0.1:{port}/mcp/",
            headers={"Authorization": f"Bearer {token}"},
        )
        async with Client(transport) as client:
            tools = await client.list_tools()
        return [tool.name for tool in tools]


if __name__ == "__main__":
    unittest.main()
