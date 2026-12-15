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
import argparse
import hmac
import ipaddress
import logging
import os
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from starlette.middleware import Middleware
from starlette.responses import JSONResponse

SUPPORTED_TRANSPORTS = ("stdio", "streamable-http")
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8000
DEFAULT_HTTP_PATH = "/mcp"


@dataclass(frozen=True)
class TransportConfig:
    transport: str = "stdio"
    http_host: str = DEFAULT_HTTP_HOST
    http_port: int = DEFAULT_HTTP_PORT
    http_path: str = DEFAULT_HTTP_PATH
    http_token: str | None = field(default=None, repr=False)

    def endpoint_url(self) -> str:
        host = self.http_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        path = self.http_path if self.http_path.endswith("/") else self.http_path + "/"
        return f"http://{host}:{self.http_port}{path}"


def add_transport_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--mcp-transport",
        choices=SUPPORTED_TRANSPORTS,
        default=None,
        help="MCP transport: stdio or streamable-http (default: stdio)",
    )
    parser.add_argument(
        "--mcp-http-host",
        type=str,
        default=None,
        help="MCP HTTP listen address (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--mcp-http-port",
        type=int,
        default=None,
        help="MCP HTTP listen port (default: 8000)",
    )
    parser.add_argument(
        "--mcp-http-path",
        type=str,
        default=None,
        help="MCP HTTP endpoint path (default: /mcp)",
    )


def _resolve_text(cli_value: Any, env_name: str, default: str) -> str:
    if cli_value is not None:
        return str(cli_value)
    env_value = os.getenv(env_name)
    if env_value is None or env_value.strip() == "":
        return default
    return env_value


def transport_config_from_args(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> TransportConfig:
    transport = _resolve_text(
        getattr(args, "mcp_transport", None), "IOTDB_MCP_TRANSPORT", "stdio"
    ).strip().lower()
    if transport not in SUPPORTED_TRANSPORTS:
        parser.error(
            "invalid MCP transport %r; use one of: %s (--mcp-transport / IOTDB_MCP_TRANSPORT)"
            % (transport, ", ".join(SUPPORTED_TRANSPORTS))
        )

    host = _resolve_text(
        getattr(args, "mcp_http_host", None),
        "IOTDB_MCP_HTTP_HOST",
        DEFAULT_HTTP_HOST,
    ).strip()
    if not host:
        parser.error(
            "MCP HTTP host must not be empty (--mcp-http-host / IOTDB_MCP_HTTP_HOST)"
        )

    port_raw = _resolve_text(
        getattr(args, "mcp_http_port", None),
        "IOTDB_MCP_HTTP_PORT",
        str(DEFAULT_HTTP_PORT),
    ).strip()
    try:
        port = int(port_raw)
    except ValueError:
        parser.error(
            "invalid MCP HTTP port %r: must be an integer between 1 and 65535"
            " (--mcp-http-port / IOTDB_MCP_HTTP_PORT)" % port_raw
        )
    if not 1 <= port <= 65535:
        parser.error(
            "invalid MCP HTTP port %s: must be between 1 and 65535"
            " (--mcp-http-port / IOTDB_MCP_HTTP_PORT)" % port
        )

    path = _resolve_text(
        getattr(args, "mcp_http_path", None),
        "IOTDB_MCP_HTTP_PATH",
        DEFAULT_HTTP_PATH,
    ).strip()
    if not path.startswith("/"):
        path = "/" + path
    path = path.rstrip("/")
    if not path:
        parser.error(
            "invalid MCP HTTP path: must not be empty or '/'"
            " (--mcp-http-path / IOTDB_MCP_HTTP_PATH)"
        )

    token = os.getenv("IOTDB_MCP_HTTP_TOKEN")
    token = token.strip() if token else None
    if not token:
        token = None
    if token is not None and not token.isascii():
        parser.error("invalid IOTDB_MCP_HTTP_TOKEN: must contain ASCII characters only")

    return TransportConfig(
        transport=transport,
        http_host=host,
        http_port=port,
        http_path=path,
        http_token=token,
    )


def is_loopback_host(host: str) -> bool:
    value = host.strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    if not value:
        return False
    if value.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def _origin_is_loopback(raw_origin: bytes) -> bool:
    try:
        origin = raw_origin.decode("latin-1").strip()
        hostname = urlsplit(origin).hostname
    except (UnicodeDecodeError, ValueError):
        return False
    if not hostname:
        return False
    return is_loopback_host(hostname)


class HttpAccessGuard:
    """ASGI guard enforcing loopback Origin and optional static Bearer auth."""

    def __init__(self, app: Any, token: str | None = None) -> None:
        self.app = app
        self.token = token

    def _authorized(self, raw_authorization: bytes) -> bool:
        scheme, _, credentials = raw_authorization.partition(b" ")
        if scheme.lower() != b"bearer" or not self.token:
            return False
        try:
            expected = self.token.encode("latin-1")
        except UnicodeEncodeError:
            return False
        return hmac.compare_digest(credentials.strip(), expected)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {key.lower(): value for key, value in scope.get("headers", [])}
        origin = headers.get(b"origin")
        if origin is not None and not _origin_is_loopback(origin):
            response = JSONResponse({"error": "forbidden_origin"}, status_code=403)
            await response(scope, receive, send)
            return
        if self.token and not self._authorized(headers.get(b"authorization", b"")):
            response = JSONResponse(
                {"error": "unauthorized"},
                status_code=401,
                headers={"WWW-Authenticate": "Bearer"},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def run_mcp_server(mcp: Any, cfg: TransportConfig, logger: logging.Logger) -> None:
    if cfg.transport == "stdio":
        logger.info("iotdb_mcp_server running with stdio transport")
        mcp.run(transport="stdio")
        return
    if cfg.transport != "streamable-http":
        raise ValueError(f"Unsupported MCP transport: {cfg.transport}")

    if not is_loopback_host(cfg.http_host):
        logger.warning(
            "MCP HTTP endpoint is bound to non-loopback address %s; any client that can reach it can call IoTDB tools with this server's credentials and policy. Expose it only on a trusted network or behind an authenticating, TLS-terminating reverse proxy.",
            cfg.http_host,
        )
        if not cfg.http_token:
            logger.warning(
                "IOTDB_MCP_HTTP_TOKEN is not set; the MCP HTTP endpoint accepts unauthenticated requests."
            )

    auth_label = "bearer token" if cfg.http_token else "none"
    logger.info(
        "iotdb_mcp_server running with streamable-http transport at %s (auth: %s)",
        cfg.endpoint_url(),
        auth_label,
    )
    mcp.run(
        transport="streamable-http",
        host=cfg.http_host,
        port=cfg.http_port,
        path=cfg.http_path,
        middleware=[Middleware(HttpAccessGuard, token=cfg.http_token)],
    )
