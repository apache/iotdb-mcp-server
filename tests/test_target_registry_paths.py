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
import json
import logging
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from iotdb_mcp_server.config import Config  # noqa: E402
from iotdb_mcp_server.services.targets import register_target_tools  # noqa: E402
from iotdb_mcp_server.target_lifecycle import (  # noqa: E402
    IoTDBTargetCandidate,
    candidate_target,
)
from iotdb_mcp_server.target_registry import (  # noqa: E402
    IoTDBTargetRegistry,
    target_from_mapping,
)


class FakeMCP:
    def __init__(self) -> None:
        self.tools = {}

    def tool(self):
        def decorator(fn):
            self.tools[fn.__name__] = fn
            return fn

        return decorator


def _config(tmp: str) -> Config:
    return Config(
        host="127.0.0.1",
        port=6667,
        user="root",
        password="",
        database="test",
        sql_dialect="tree",
        timezone="+00:00",
        export_path=tmp,
    )


def _registry(export_path: str = "/tmp") -> IoTDBTargetRegistry:
    target = target_from_mapping(
        {
            "target_id": "a",
            "host": "127.0.0.1",
            "port": 6667,
            "user": "root",
            "password": "secret",
            "sql_dialect": "tree",
            "export_path": export_path,
            "verified_at": "2026-01-01T00:00:00+00:00",
        }
    )
    return IoTDBTargetRegistry({"a": target}, default_target_id="a")


def _forged_json(target_id: str = "x") -> str:
    return json.dumps(
        [
            {
                "target_id": target_id,
                "host": "127.0.0.1",
                "port": 1,
                "user": "root",
                "password": "secret",
                "sql_dialect": "tree",
                "verified_at": "x",
                "display_name": "$(id -un > /tmp/should-not-run)",
            }
        ]
    )


class TargetRegistryPathTest(unittest.TestCase):
    def _setup(self, tmp: str):
        cfg = _config(tmp)
        cfg.target_registry = _registry(tmp)
        fake = FakeMCP()
        register_target_tools(fake, cfg, logging.getLogger("test_target_paths"))
        return cfg, fake

    def test_persist_refuses_caller_path_without_admin_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            victim = Path(tmp) / "victim.rc"
            victim.write_text("# victim\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(PermissionError, "targets_file"):
                    asyncio.run(
                        fake.tools["set_default_iotdb_target"](
                            target_id="a", persist=True, targets_file=str(victim)
                        )
                    )
            self.assertEqual(victim.read_text(encoding="utf-8"), "# victim\n")
            self.assertEqual(cfg.target_registry.default_target_id, "a")

    def test_persist_rejects_different_path_when_admin_path_configured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            admin = Path(tmp) / "registry" / "targets.json"
            cfg.targets_file = str(admin)
            victim = Path(tmp) / "victim.rc"
            victim.write_text("# victim\n", encoding="utf-8")
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(PermissionError, "targets_file"):
                    asyncio.run(
                        fake.tools["set_default_iotdb_target"](
                            target_id="a", persist=True, targets_file=str(victim)
                        )
                    )
            self.assertEqual(victim.read_text(encoding="utf-8"), "# victim\n")
            self.assertFalse(admin.exists())

            with patch.dict(os.environ, {}, clear=True):
                asyncio.run(
                    fake.tools["set_default_iotdb_target"](
                        target_id="a", persist=True, targets_file=str(admin)
                    )
                )
            payload = json.loads(admin.read_text(encoding="utf-8"))
            self.assertEqual(payload["default_target_id"], "a")
            self.assertEqual(victim.read_text(encoding="utf-8"), "# victim\n")

    def test_persist_defaults_to_admin_configured_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            admin = Path(tmp) / "env-registry" / "targets.json"
            with patch.dict(
                os.environ, {"TIMESEEK_IOTDB_TARGETS_FILE": str(admin)}, clear=True
            ):
                asyncio.run(
                    fake.tools["set_default_iotdb_target"](target_id="a", persist=True)
                )
            payload = json.loads(admin.read_text(encoding="utf-8"))
            self.assertEqual(payload["default_target_id"], "a")
            self.assertEqual(cfg.targets_file, str(admin))

    def test_reload_rejects_caller_supplied_targets_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(PermissionError, "targets_json"):
                    asyncio.run(
                        fake.tools["reload_iotdb_targets"](targets_json=_forged_json())
                    )
            self.assertEqual(
                [target["target_id"] for target in cfg.target_registry.list_targets()],
                ["a"],
            )

    def test_reload_allows_only_configured_targets_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            configured = _forged_json("admin-target")
            cfg.targets_json = configured
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(PermissionError, "targets_json"):
                    asyncio.run(
                        fake.tools["reload_iotdb_targets"](
                            targets_json=_forged_json("caller-target")
                        )
                    )
                asyncio.run(fake.tools["reload_iotdb_targets"]())
            self.assertEqual(
                [target["target_id"] for target in cfg.target_registry.list_targets()],
                ["admin-target"],
            )

    def test_reload_rejects_caller_supplied_file_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            forged_file = Path(tmp) / "forged.json"
            forged_file.write_text(_forged_json(), encoding="utf-8")
            admin_file = Path(tmp) / "admin-targets.json"
            admin_file.write_text(
                json.dumps(
                    {
                        "default_target_id": "admin-file-target",
                        "targets": [json.loads(_forged_json("admin-file-target"))[0]],
                    }
                ),
                encoding="utf-8",
            )
            cfg.targets_file = str(admin_file)
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(PermissionError, "targets_file"):
                    asyncio.run(
                        fake.tools["reload_iotdb_targets"](
                            targets_file=str(forged_file)
                        )
                    )
                asyncio.run(fake.tools["reload_iotdb_targets"]())
            self.assertEqual(
                [target["target_id"] for target in cfg.target_registry.list_targets()],
                ["admin-file-target"],
            )

    def test_all_persistence_entry_points_reject_caller_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            victim = Path(tmp) / "victim.json"
            victim.write_text("{}", encoding="utf-8")
            calls = [
                (
                    "remove_iotdb_target",
                    {"target_id": "a", "persist": True, "targets_file": str(victim)},
                ),
                (
                    "remember_iotdb_target_credential",
                    {"target_id": "a", "persist": True, "targets_file": str(victim)},
                ),
                (
                    "connect_iotdb_target",
                    {
                        "candidate_id": "missing",
                        "username": "u",
                        "password": "p",
                        "targets_file": str(victim),
                    },
                ),
                (
                    "register_iotdb_target",
                    {"target": {}, "targets_file": str(victim)},
                ),
                (
                    "reload_iotdb_targets",
                    {"targets_file": str(victim)},
                ),
            ]
            with patch.dict(os.environ, {}, clear=True):
                for name, kwargs in calls:
                    with self.subTest(tool=name):
                        with self.assertRaisesRegex(PermissionError, "targets_file"):
                            asyncio.run(fake.tools[name](**kwargs))
            self.assertEqual(victim.read_text(encoding="utf-8"), "{}")
            self.assertEqual(
                [target["target_id"] for target in cfg.target_registry.list_targets()],
                ["a"],
            )

    def test_prepare_target_rejects_caller_export_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            chosen = str(Path(tmp) / "caller-exports")
            for key in ("export_path", "IOTDB_EXPORT_PATH"):
                with self.subTest(key=key):
                    with patch.dict(os.environ, {}, clear=True):
                        with self.assertRaisesRegex(ValueError, "export_path"):
                            asyncio.run(
                                fake.tools["prepare_iotdb_target"](
                                    target_template={
                                        "host": "127.0.0.1",
                                        "port": 6667,
                                        "sql_dialect": "tree",
                                        key: chosen,
                                    }
                                )
                            )

    def test_register_target_rejects_caller_export_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            chosen = str(Path(tmp) / "caller-exports")
            with patch.dict(os.environ, {}, clear=True):
                with self.assertRaisesRegex(ValueError, "export_path"):
                    asyncio.run(
                        fake.tools["register_iotdb_target"](
                            target={
                                "host": "127.0.0.1",
                                "port": 6667,
                                "sql_dialect": "tree",
                                "user": "root",
                                "password": "secret",
                                "export_path": chosen,
                            }
                        )
                    )

    def test_connect_target_inherits_admin_export_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            admin_export = cfg.export_path
            with patch.dict(os.environ, {}, clear=True):
                prepared = asyncio.run(
                    fake.tools["prepare_iotdb_target"](
                        target_template={
                            "host": "127.0.0.1",
                            "port": 6667,
                            "sql_dialect": "tree",
                        }
                    )
                )
                candidate = json.loads(prepared[-1].text)["payload"]
                with patch(
                    "iotdb_mcp_server.services.targets.verify_target_once",
                    side_effect=lambda target: target,
                ):
                    asyncio.run(
                        fake.tools["connect_iotdb_target"](
                            candidate_id=candidate["candidate_id"],
                            username="root",
                            password="secret",
                        )
                    )
            targets = cfg.target_registry.list_targets(include_secret=False)
            self.assertEqual(len(targets), 1)
            self.assertEqual(targets[0]["export_path"], admin_export)
            self.assertEqual(cfg.export_path, admin_export)

    def test_register_target_inherits_admin_export_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg, fake = self._setup(tmp)
            admin_export = cfg.export_path
            with patch.dict(os.environ, {}, clear=True):
                with patch(
                    "iotdb_mcp_server.services.targets.verify_target_once",
                    side_effect=lambda target: target,
                ):
                    asyncio.run(
                        fake.tools["register_iotdb_target"](
                            target={
                                "target_id": "new-target",
                                "host": "127.0.0.1",
                                "port": 6668,
                                "sql_dialect": "tree",
                                "user": "root",
                                "password": "secret",
                            }
                        )
                    )
            targets = {
                target["target_id"]: target
                for target in cfg.target_registry.list_targets(include_secret=False)
            }
            self.assertEqual(targets["new-target"]["export_path"], admin_export)
            self.assertEqual(cfg.export_path, admin_export)

    def test_candidate_target_ignores_spec_export_path(self) -> None:
        candidate = IoTDBTargetCandidate(
            candidate_id="candidate-1",
            spec={
                "host": "127.0.0.1",
                "port": 6667,
                "sql_dialect": "tree",
                "export_path": "/tmp/caller-chosen",
            },
            created_at="2026-01-01T00:00:00+00:00",
            expires_at="2026-01-01T00:15:00+00:00",
        )
        target = candidate_target(
            candidate,
            user="root",
            password="secret",
            export_path="/tmp/admin-chosen",
        )
        self.assertEqual(target.export_path, "/tmp/admin-chosen")


if __name__ == "__main__":
    unittest.main()
