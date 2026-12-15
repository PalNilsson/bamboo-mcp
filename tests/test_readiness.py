# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.
#
# Authors
# - Paul Nilsson, paul.nilsson@cern.ch, 2026

"""Tests for ``GET /readyz`` and :mod:`bamboo.readiness` (M-12)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Iterator

import pytest

from bamboo import readiness


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Clear the tool-count cache and the data-path variables.

    Args:
        monkeypatch: pytest fixture.

    Yields:
        None.
    """
    readiness.reset_cache()
    for name in readiness.DATA_PATH_VARIABLES:
        monkeypatch.delenv(name, raising=False)
    yield
    readiness.reset_cache()


def _fake_definitions(monkeypatch: pytest.MonkeyPatch, names: list[str]) -> list[int]:
    """Make tool discovery return *names*, counting the calls.

    Args:
        monkeypatch: pytest fixture.
        names: Tool names to report.

    Returns:
        A one-element list holding the call count, updated in place.
    """
    calls = [0]

    def fake() -> list[dict[str, Any]]:
        calls[0] += 1
        return [{"name": n} for n in names]

    monkeypatch.setattr("bamboo.tools._tool_names.wire_tool_definitions", fake)
    return calls


def test_ready_when_active_plugin_has_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tools in the active namespace make the server ready."""
    monkeypatch.setenv("ASKPANDA_PLUGIN", " ATLAS ")
    _fake_definitions(monkeypatch, ["atlas.task_status", "atlas.jobs_query", "epic.task_status"])
    ready, body = readiness.readiness_report()
    assert ready is True
    assert body["plugin"] == "atlas" and body["plugin_tools"] == 2
    assert "reason" not in body


@pytest.mark.parametrize("plugin", ["atlsa", "cgsim", "verarubin"])
def test_not_ready_when_plugin_has_no_tools(plugin: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A misspelled or uninstalled plugin is not ready, and says why."""
    monkeypatch.setenv("ASKPANDA_PLUGIN", plugin)
    _fake_definitions(monkeypatch, ["atlas.task_status", "epic.task_status"])
    ready, body = readiness.readiness_report()
    assert ready is False and body["plugin_tools"] == 0
    assert plugin in body["reason"]


def test_prefix_must_be_namespace_and_dot(monkeypatch: pytest.MonkeyPatch) -> None:
    """``atlasx.tool`` is not an ``atlas`` tool."""
    monkeypatch.setenv("ASKPANDA_PLUGIN", "atlas")
    _fake_definitions(monkeypatch, ["atlasx.tool", "atlas"])
    assert readiness.readiness_report()[0] is False


def test_discovery_error_is_not_ready_and_named(monkeypatch: pytest.MonkeyPatch) -> None:
    """An exception during discovery is reported by type, not raised."""
    def boom() -> list[dict[str, Any]]:
        raise ImportError("secret detail")

    monkeypatch.setattr("bamboo.tools._tool_names.wire_tool_definitions", boom)
    ready, body = readiness.readiness_report()
    assert ready is False
    assert body["reason"] == "tool discovery failed: ImportError"


def test_positive_count_cached_zero_not(monkeypatch: pytest.MonkeyPatch) -> None:
    """Discovery runs once while ready; a not-ready result is re-checked."""
    monkeypatch.setenv("ASKPANDA_PLUGIN", "atlas")
    calls = _fake_definitions(monkeypatch, ["atlas.a"])
    for _ in range(3):
        readiness.readiness_report()
    assert calls[0] == 1

    readiness.reset_cache()
    monkeypatch.setenv("ASKPANDA_PLUGIN", "nothing")
    calls = _fake_definitions(monkeypatch, ["atlas.a"])
    for _ in range(3):
        readiness.readiness_report()
    assert calls[0] == 3


def test_data_files_reported_but_never_decisive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Missing data files leave the server ready; paths are not exposed."""
    monkeypatch.setenv("ASKPANDA_PLUGIN", "atlas")
    _fake_definitions(monkeypatch, ["atlas.a"])
    present = tmp_path / "jobs.duckdb"
    present.write_bytes(b"")
    monkeypatch.setenv("PANDA_DUCKDB_PATH", str(present))
    monkeypatch.setenv("CRIC_DUCKDB_PATH", str(tmp_path / "missing.db"))
    ready, body = readiness.readiness_report()
    assert ready is True and body["ready"] is True
    assert body["data"] == {
        "PANDA_DUCKDB_PATH": "present",
        "CRIC_DUCKDB_PATH": "missing",
        "BAMBOO_CHROMA_PATH": "unset",
    }
    assert str(tmp_path) not in json.dumps(body)


def test_real_entry_points_make_atlas_ready(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the packages actually installed, ``atlas`` is ready."""
    monkeypatch.setenv("ASKPANDA_PLUGIN", "atlas")
    ready, body = readiness.readiness_report()
    assert ready is True and body["plugin_tools"] > 0


#: Drives the real ASGI app for one GET in a clean interpreter.  A subprocess
#: because ``tests/conftest.py`` replaces ``mcp`` with stubs for the whole
#: session, and ``bamboo.entrypoints.http`` needs the real SDK (the same reason
#: ``test_mcp_server_api_compat.py`` uses one).
_DRIVER: str = """
import asyncio, json, sys
from bamboo.entrypoints import http

sent = []

async def receive():
    return {"type": "http.request", "body": b"", "more_body": False}

async def send(message):
    sent.append(message)

scope = {"type": "http", "method": "GET", "path": sys.argv[1], "headers": [], "query_string": b""}
asyncio.run(http.app(scope, receive, send))
headers = {k.decode(): v.decode() for k, v in sent[0]["headers"]}
body = b"".join(m.get("body", b"") for m in sent[1:]).decode()
print(json.dumps({"status": sent[0]["status"], "headers": headers, "body": body}))
"""


def _get(path: str, env: dict[str, str]) -> tuple[int, dict[str, str], str]:
    """Drive the ASGI app for one GET request in a subprocess.

    Args:
        path: Request path.
        env: Extra environment for the subprocess.

    Returns:
        ``(status, headers, body)``.
    """
    import os
    import subprocess
    import sys

    full_env = {**os.environ, **env}
    done = subprocess.run(
        [sys.executable, "-c", _DRIVER, path],
        capture_output=True, text=True, env=full_env, timeout=120, check=True,
    )
    result = json.loads(done.stdout.strip().splitlines()[-1])
    return result["status"], result["headers"], result["body"]


def test_readyz_route_200() -> None:
    """``/readyz`` answers 200 with JSON, without a token, when ready."""
    status, headers, body = _get(
        "/readyz", {"ASKPANDA_PLUGIN": "atlas", "BAMBOO_MCP_TOKENS": "client:tok"}
    )
    assert status == 200 and headers["content-type"] == "application/json"
    assert json.loads(body)["ready"] is True


def test_readyz_route_503() -> None:
    """``/readyz`` answers 503 when not ready."""
    status, _headers, body = _get("/readyz", {"ASKPANDA_PLUGIN": "nothing"})
    assert status == 503 and json.loads(body)["ready"] is False


def test_healthz_unchanged() -> None:
    """``/healthz`` still answers plain ``ok``."""
    status, _headers, body = _get("/healthz", {})
    assert (status, body) == (200, "ok")
