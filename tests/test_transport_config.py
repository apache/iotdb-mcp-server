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

import argparse
import io
import logging
import os
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import Mock, patch

from starlette.middleware import Middleware

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from iotdb_mcp_server.config import Config  # noqa: E402
from iotdb_mcp_server.transport import (  # noqa: E402
    HttpAccessGuard,
    TransportConfig,
    add_transport_arguments,
    is_loopback_host,
    run_mcp_server,
    transport_config_from_args,
)


def load_config(argv: list[str] | None = None, env: dict[str, str] | None = None) -> Config:
    with (
        patch.dict(os.environ, env or {}, clear=True),
        patch.object(sys, "argv", argv or ["iotdb-mcp-server"]),
    ):
        return Config.from_env_arguments()


def parse_transport(argv: list[str], env: dict[str, str] | None = None) -> TransportConfig:
    parser = argparse.ArgumentParser()
    add_transport_arguments(parser)
    with patch.dict(os.environ, env or {}, clear=True):
        args = parser.parse_args(argv)
        return transport_config_from_args(args, parser)


class TransportConfigTest(unittest.TestCase):
    def test_defaults_to_stdio_with_loopback_http_settings(self) -> None:
        config = load_config()

        self.assertEqual(
            config.transport,
            TransportConfig("stdio", "127.0.0.1", 8000, "/mcp", None),
        )

    def test_cli_overrides_environment_for_all_http_options(self) -> None:
        config = load_config(
            argv=[
                "iotdb-mcp-server",
                "--mcp-transport",
                "streamable-http",
                "--mcp-http-host",
                "cli-host",
                "--mcp-http-port",
                "9100",
                "--mcp-http-path",
                "/cli-path/",
            ],
            env={
                "IOTDB_MCP_TRANSPORT": "stdio",
                "IOTDB_MCP_HTTP_HOST": "env-host",
                "IOTDB_MCP_HTTP_PORT": "9000",
                "IOTDB_MCP_HTTP_PATH": "/env-path",
            },
        )

        self.assertEqual(config.transport.transport, "streamable-http")
        self.assertEqual(config.transport.http_host, "cli-host")
        self.assertEqual(config.transport.http_port, 9100)
        self.assertEqual(config.transport.http_path, "/cli-path")

    def test_environment_overrides_defaults(self) -> None:
        config = load_config(
            env={
                "IOTDB_MCP_TRANSPORT": "streamable-http",
                "IOTDB_MCP_HTTP_HOST": "0.0.0.0",
                "IOTDB_MCP_HTTP_PORT": "9000",
                "IOTDB_MCP_HTTP_PATH": "/custom/",
            }
        )

        self.assertEqual(config.transport.transport, "streamable-http")
        self.assertEqual(config.transport.http_host, "0.0.0.0")
        self.assertEqual(config.transport.http_port, 9000)
        self.assertEqual(config.transport.http_path, "/custom")

    def test_iotdb_connection_options_are_isolated_from_mcp_http_options(self) -> None:
        config = load_config(
            argv=[
                "iotdb-mcp-server",
                "--host",
                "db-host",
                "--port",
                "6668",
                "--mcp-http-host",
                "0.0.0.0",
                "--mcp-http-port",
                "9000",
            ]
        )

        self.assertEqual(config.host, "db-host")
        self.assertEqual(config.port, 6668)
        self.assertEqual(config.transport.http_host, "0.0.0.0")
        self.assertEqual(config.transport.http_port, 9000)

    def test_iotdb_env_does_not_change_mcp_http_listen_address(self) -> None:
        config = load_config(env={"IOTDB_HOST": "db-env", "IOTDB_PORT": "6670"})

        self.assertEqual(config.host, "db-env")
        self.assertEqual(config.port, 6670)
        self.assertEqual(config.transport.http_host, "127.0.0.1")
        self.assertEqual(config.transport.http_port, 8000)

    def test_mcp_http_env_does_not_change_iotdb_connection(self) -> None:
        config = load_config(
            env={"IOTDB_MCP_HTTP_HOST": "0.0.0.0", "IOTDB_MCP_HTTP_PORT": "9000"}
        )

        self.assertNotEqual(config.host, "0.0.0.0")
        self.assertNotEqual(config.port, 9000)
        self.assertEqual(config.transport.http_host, "0.0.0.0")
        self.assertEqual(config.transport.http_port, 9000)

    def test_invalid_transport_via_cli_or_env_exits_with_code_2(self) -> None:
        for value in ("sse", "http", "foo"):
            with self.subTest(source="cli", value=value):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                    load_config(argv=["iotdb-mcp-server", "--mcp-transport", value])
                self.assertEqual(cm.exception.code, 2)
            with self.subTest(source="env", value=value):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                    load_config(env={"IOTDB_MCP_TRANSPORT": value})
                self.assertEqual(cm.exception.code, 2)

    def test_invalid_http_port_exits_with_code_2(self) -> None:
        for value in ("0", "65536", "abc"):
            with self.subTest(value=value):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                    load_config(env={"IOTDB_MCP_HTTP_PORT": value})
                self.assertEqual(cm.exception.code, 2)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            load_config(argv=["iotdb-mcp-server", "--mcp-http-port", "0"])
        self.assertEqual(cm.exception.code, 2)

    def test_invalid_http_path_exits_with_code_2(self) -> None:
        for value in ("/", ""):
            with self.subTest(value=value):
                with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
                    load_config(argv=["iotdb-mcp-server", "--mcp-http-path", value])
                self.assertEqual(cm.exception.code, 2)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            load_config(env={"IOTDB_MCP_HTTP_PATH": "/"})
        self.assertEqual(cm.exception.code, 2)

    def test_http_path_is_normalized(self) -> None:
        cases = {"mcp": "/mcp", "/mcp/": "/mcp", "/a/b/": "/a/b"}
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                cfg = parse_transport(["--mcp-http-path", raw])
                self.assertEqual(cfg.http_path, expected)

    def test_non_ascii_http_token_exits_with_code_2(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as cm:
            load_config(env={"IOTDB_MCP_HTTP_TOKEN": "tökén-秘密"})
        self.assertEqual(cm.exception.code, 2)

    def test_endpoint_url_adds_brackets_for_ipv6_and_trailing_slash(self) -> None:
        self.assertEqual(
            TransportConfig(http_host="::1", http_port=8000, http_path="/mcp").endpoint_url(),
            "http://[::1]:8000/mcp/",
        )


class RunMcpServerTest(unittest.TestCase):
    def test_default_run_uses_stdio_only(self) -> None:
        mcp = Mock()
        logger = logging.getLogger("test.transport.stdio")

        with self.assertLogs(logger, level="INFO") as logs:
            run_mcp_server(mcp, TransportConfig(), logger)

        mcp.run.assert_called_once_with(transport="stdio")
        self.assertEqual(
            logs.output,
            ["INFO:test.transport.stdio:iotdb_mcp_server running with stdio transport"],
        )

    def test_stdio_ignores_http_settings(self) -> None:
        cfg = TransportConfig(
            transport="stdio",
            http_host="0.0.0.0",
            http_port=9000,
            http_path="/custom",
            http_token="secret-token",
        )
        mcp = Mock()
        logger = logging.getLogger("test.transport.stdio_env")

        with self.assertLogs(logger, level="INFO") as logs:
            run_mcp_server(mcp, cfg, logger)

        mcp.run.assert_called_once_with(transport="stdio")
        self.assertEqual(
            logs.output,
            ["INFO:test.transport.stdio_env:iotdb_mcp_server running with stdio transport"],
        )

    def test_streamable_http_run_configuration_without_token(self) -> None:
        mcp = Mock()
        logger = logging.getLogger("test.transport.http")
        cfg = TransportConfig(transport="streamable-http")

        with self.assertLogs(logger, level="INFO") as logs:
            run_mcp_server(mcp, cfg, logger)

        mcp.run.assert_called_once()
        kwargs = mcp.run.call_args.kwargs
        self.assertEqual(kwargs["transport"], "streamable-http")
        self.assertEqual(kwargs["host"], "127.0.0.1")
        self.assertEqual(kwargs["port"], 8000)
        self.assertEqual(kwargs["path"], "/mcp")
        middleware = kwargs["middleware"]
        self.assertEqual(len(middleware), 1)
        self.assertIsInstance(middleware[0], Middleware)
        self.assertIs(middleware[0].cls, HttpAccessGuard)
        self.assertIsNone(middleware[0].kwargs.get("token"))
        joined = "\n".join(logs.output)
        self.assertIn("http://127.0.0.1:8000/mcp/", joined)
        self.assertIn("auth: none", joined)

    def test_streamable_http_run_configuration_with_token_redacts_token(self) -> None:
        mcp = Mock()
        logger = logging.getLogger("test.transport.http_auth")
        token = "super-secret-http-token"
        cfg = TransportConfig(
            transport="streamable-http",
            http_host="127.0.0.1",
            http_port=8000,
            http_path="/mcp",
            http_token=token,
        )

        with self.assertLogs(logger, level="INFO") as logs:
            run_mcp_server(mcp, cfg, logger)

        kwargs = mcp.run.call_args.kwargs
        middleware = kwargs["middleware"]
        self.assertEqual(len(middleware), 1)
        self.assertEqual(middleware[0].cls, HttpAccessGuard)
        self.assertEqual(middleware[0].kwargs.get("token"), token)
        joined = "\n".join(logs.output)
        self.assertIn("auth: bearer token", joined)
        self.assertNotIn(token, joined)

    def test_non_loopback_host_warns_and_missing_token_warns_again(self) -> None:
        for host in ("0.0.0.0", "::"):
            with self.subTest(host=host):
                mcp = Mock()
                logger = logging.getLogger(f"test.transport.nonloopback.{host}")
                cfg = TransportConfig(transport="streamable-http", http_host=host)

                with self.assertLogs(logger, level="WARNING") as logs:
                    run_mcp_server(mcp, cfg, logger)

                joined = "\n".join(logs.output)
                self.assertIn("non-loopback address", joined)
                self.assertIn(host, joined)
                self.assertIn("IOTDB_MCP_HTTP_TOKEN is not set", joined)
                self.assertEqual(len(logs.output), 2)

    def test_non_loopback_host_with_token_warns_only_about_binding(self) -> None:
        mcp = Mock()
        logger = logging.getLogger("test.transport.nonloopback.token")
        cfg = TransportConfig(
            transport="streamable-http",
            http_host="0.0.0.0",
            http_token="secret-token",
        )

        with self.assertLogs(logger, level="WARNING") as logs:
            run_mcp_server(mcp, cfg, logger)

        self.assertEqual(len(logs.output), 1)
        self.assertIn("non-loopback address", logs.output[0])
        self.assertNotIn("IOTDB_MCP_HTTP_TOKEN is not set", logs.output[0])

    def test_loopback_hosts_emit_no_warnings(self) -> None:
        for host in ("127.0.0.1", "127.0.0.2", "localhost", "::1"):
            with self.subTest(host=host):
                self.assertTrue(is_loopback_host(host))
                logger = logging.getLogger(f"test.transport.loopback.{host}")
                mcp = Mock()
                cfg = TransportConfig(transport="streamable-http", http_host=host)
                with self.assertNoLogs(logger, level="WARNING"):
                    run_mcp_server(mcp, cfg, logger)
                mcp.run.assert_called_once()

    def test_non_loopback_detection_for_other_addresses(self) -> None:
        for host in ("0.0.0.0", "::", "evil.example"):
            with self.subTest(host=host):
                self.assertFalse(is_loopback_host(host))

    def test_token_never_appears_in_config_repr_or_safe_dict(self) -> None:
        token = "super-secret-http-token"
        config = load_config(
            env={
                "IOTDB_MCP_TRANSPORT": "streamable-http",
                "IOTDB_MCP_HTTP_TOKEN": token,
            }
        )

        self.assertEqual(config.transport.http_token, token)
        self.assertNotIn(token, repr(config))
        self.assertNotIn(token, repr(config.transport))
        self.assertNotIn(token, str(config.safe_dict()))


if __name__ == "__main__":
    unittest.main()
