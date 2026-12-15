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

"""Readiness report for ``GET /readyz`` (M-12).

``/healthz`` answers "is the process up".  ``/readyz`` answers "can this
server do its job", and is used by the container's operators and, in
Kubernetes, by the readiness probe.

**What makes it not ready.**  Only a condition that a restart or a
configuration change fixes, and that would otherwise fail every request:
the active plugin (``ASKPANDA_PLUGIN``) has no tools installed.  That is a
misspelled plugin name or a package missing from the image, and without it
the server advertises only the core tools.

**What it reports but does not fail on.**  Whether each configured data file
exists.  The services write them on their own schedule; a fresh volume has
none yet, and the tools that read them already explain their absence.  Failing
readiness on them would take the whole server out of rotation for a condition
that affects a few tools and fixes itself.

External services (BigPanDA, the LLM, OpenSearch) are deliberately not
checked: a probe that follows a remote outage turns one failing dependency
into a server that answers nothing.

The plugin's tool count is cached after the first successful check, because
the installed entry points cannot change while the process runs.  The data
files are checked on every call.

The body carries counts and booleans only, never paths or configuration
values, since the endpoint is unauthenticated.
"""
from __future__ import annotations

import os
import threading
from typing import Any

#: Data files reported on, by the variable that configures each.
DATA_PATH_VARIABLES: tuple[str, ...] = (
    "PANDA_DUCKDB_PATH",
    "CRIC_DUCKDB_PATH",
    "BAMBOO_CHROMA_PATH",
)

_cache_lock: threading.Lock = threading.Lock()
_plugin_tool_counts: dict[str, int] = {}


def active_plugin() -> str:
    """Return the active plugin namespace, as ``list_tools`` reads it.

    Returns:
        The lower-cased ``ASKPANDA_PLUGIN``, default ``atlas``.
    """
    return os.getenv("ASKPANDA_PLUGIN", "atlas").strip().lower()


def count_plugin_tools(plugin: str) -> int:
    """Count installed entry-point tools in a plugin's namespace.

    A positive count is cached; zero is not, so a check after a fix is not
    answered from a stale result.

    Args:
        plugin: Namespace, e.g. ``atlas``.

    Returns:
        Number of tools named ``<plugin>.<something>``.
    """
    with _cache_lock:
        if plugin in _plugin_tool_counts:
            return _plugin_tool_counts[plugin]
    from bamboo.tools._tool_names import wire_tool_definitions  # pylint: disable=import-outside-toplevel

    prefix = plugin + "."
    count = sum(1 for d in wire_tool_definitions() if str(d.get("name", "")).startswith(prefix))
    if count:
        with _cache_lock:
            _plugin_tool_counts[plugin] = count
    return count


def reset_cache() -> None:
    """Forget cached tool counts.  For tests.

    Returns:
        None.
    """
    with _cache_lock:
        _plugin_tool_counts.clear()


def data_status() -> dict[str, str]:
    """Report each configured data file as present, missing or unset.

    Returns:
        ``{variable: "present" | "missing" | "unset"}``.
    """
    status: dict[str, str] = {}
    for name in DATA_PATH_VARIABLES:
        path = os.getenv(name, "").strip()
        if not path:
            status[name] = "unset"
        else:
            status[name] = "present" if os.path.exists(path) else "missing"
    return status


def readiness_report() -> tuple[bool, dict[str, Any]]:
    """Decide readiness and build the response body.

    Returns:
        ``(ready, body)``.  ``body`` has ``ready``, ``plugin``,
        ``plugin_tools``, ``data`` and, when not ready, ``reason``.
    """
    plugin = active_plugin()
    try:
        tools = count_plugin_tools(plugin)
        error = ""
    except Exception as exc:  # pylint: disable=broad-exception-caught
        tools = 0
        error = f"tool discovery failed: {type(exc).__name__}"
    body: dict[str, Any] = {
        "ready": tools > 0,
        "plugin": plugin,
        "plugin_tools": tools,
        "data": data_status(),
    }
    if tools == 0:
        body["reason"] = error or (
            f"no tools installed for ASKPANDA_PLUGIN={plugin!r}: "
            f"the name is wrong or the plugin package is missing"
        )
    return tools > 0, body


__all__ = [
    "DATA_PATH_VARIABLES",
    "active_plugin",
    "count_plugin_tools",
    "data_status",
    "readiness_report",
    "reset_cache",
]
