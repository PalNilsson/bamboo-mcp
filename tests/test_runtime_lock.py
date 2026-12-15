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

"""Tests for the image's runtime lock and the script that makes it (M-4).

Two halves: the committed lock file's content, and the pure functions of
``scripts/make_runtime_lock.py``.  The resolution step itself needs PyPI and
is exercised by running the script, not here.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType

import pytest

REPO = Path(__file__).resolve().parents[1]
LOCK = REPO / "requirements" / "runtime-py312.txt"
SHARED = REPO / "docker" / "shared-pins.txt"
IMAGE_IN = REPO / "requirements" / "image.in"


@pytest.fixture(scope="module")
def script() -> ModuleType:
    """Import the lock script as a module.

    Returns:
        The loaded module.
    """
    path = REPO / "scripts" / "make_runtime_lock.py"
    spec = importlib.util.spec_from_file_location("make_runtime_lock", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def pins(script: ModuleType) -> dict[str, str]:
    """Return the committed lock's pins.

    Args:
        script: The lock script module.

    Returns:
        Normalised name to version.
    """
    return script.parse_pins(LOCK.read_text(encoding="utf-8").splitlines())


# ---------------------------------------------------------------------------
# The committed lock
# ---------------------------------------------------------------------------


def test_shared_format_pins_match(script: ModuleType, pins: dict[str, str]) -> None:
    """duckdb and chromadb are exactly the shared pins."""
    shared = script.parse_pins(SHARED.read_text(encoding="utf-8").splitlines())
    assert shared == {"chromadb": "1.5.9", "duckdb": "1.5.3"}
    for name, version in shared.items():
        assert pins[name] == version


def test_every_image_requirement_is_pinned(script: ModuleType, pins: dict[str, str]) -> None:
    """Each name in image.in resolved to a pin."""
    for name in script.parse_names(IMAGE_IN.read_text(encoding="utf-8").splitlines()):
        assert script.normalise(name) in pins, name


@pytest.mark.parametrize("name", ["mcp", "sqlglot", "duckdb", "requests", "pydantic", "uvicorn"])
def test_runtime_essentials_pinned(name: str, pins: dict[str, str]) -> None:
    """What the server cannot start or answer without is in the lock."""
    assert name in pins


def test_mcp_inside_supported_range(pins: dict[str, str]) -> None:
    """mcp stays within the >=1.10.0,<2.0.0 range core.py is written for."""
    major, minor = (int(part) for part in pins["mcp"].split(".")[:2])
    assert (major, minor) >= (1, 10) and major < 2


@pytest.mark.parametrize("name", [
    "pytest", "pytest-asyncio", "flake8", "pylint", "pydocstyle", "pyright", "py-spy",
    "torch", "sentence-transformers", "google-generativeai", "mistralai", "pysqlite3-binary",
    "bamboo-eval", "panda-gateway",
])
def test_excluded_packages_absent(name: str, pins: dict[str, str]) -> None:
    """Development tools, unused providers and unrelated projects stay out."""
    assert name not in pins


def test_local_packages_not_pinned(script: ModuleType, pins: dict[str, str]) -> None:
    """The local packages are built from the checkout, never pinned."""
    assert not set(pins) & script.local_names()


def test_lock_is_sorted(pins: dict[str, str]) -> None:
    """Pins are written in sorted order."""
    assert list(pins) == sorted(pins)


# ---------------------------------------------------------------------------
# The script's functions
# ---------------------------------------------------------------------------


def test_parse_pins_ignores_editables_and_comments(script: ModuleType) -> None:
    """Only ``name==version`` lines count, names normalised."""
    lines = [
        "# comment", "", "PyYAML==6.0.3", "typing_extensions==4.15.0",
        "-e git+https://github.com/x/y.git@abc#egg=askpanda_atlas&subdirectory=p",
        "bamboo==1.1.0", "foo>=1",
    ]
    assert script.parse_pins(lines) == {
        "pyyaml": "6.0.3", "typing-extensions": "4.15.0", "bamboo": "1.1.0",
    }


def test_constraints_drop_local_packages(script: ModuleType) -> None:
    """The root ``bamboo`` pin from the freeze must not constrain the build."""
    assert script.constraints_from_freeze(["bamboo==1.1.0", "bamboo_core==1.1.0", "rich==15.0.0"]) == [
        "rich==15.0.0"
    ]


def test_parse_names_rejects_versions(script: ModuleType) -> None:
    """image.in carries names only."""
    assert script.parse_names(["# c", "", "chromadb", "rank-bm25  # note"]) == ["chromadb", "rank-bm25"]
    with pytest.raises(script.LockError, match="line 1"):
        script.parse_names(["chromadb==1.5.9"])


def test_closure_drops_local_packages(script: ModuleType) -> None:
    """The report's local distributions are not written to the lock."""
    report = {"install": [
        {"metadata": {"name": "bamboo_core", "version": "1.1.0"}},
        {"metadata": {"name": "askpanda-atlas", "version": "1.1.0"}},
        {"metadata": {"name": "DuckDB", "version": "1.5.3"}},
    ]}
    assert script.closure_from_report(report) == {"duckdb": "1.5.3"}


def test_check_accepts_a_matching_closure(script: ModuleType) -> None:
    """Everything pinned by the freeze, shared pins equal: no error."""
    closure = {"duckdb": "1.5.3", "rich": "15.0.0"}
    script.check_closure(closure, dict(closure), {"duckdb": "1.5.3"})


@pytest.mark.parametrize(("closure", "freeze", "shared", "fragment"), [
    ({"newpkg": "2.0"}, {}, {}, "not installed on the reference host"),
    ({"rich": "16.0"}, {"rich": "15.0.0"}, {}, "the reference host has 15.0.0"),
    ({"duckdb": "1.5.3"}, {"duckdb": "1.5.3"}, {"chromadb": "1.5.9"}, "not in the closure"),
    ({"duckdb": "1.5.2"}, {"duckdb": "1.5.2"}, {"duckdb": "1.5.3"}, "bamboo-mcp-services must use"),
])
def test_check_refuses(
    script: ModuleType, closure: dict[str, str], freeze: dict[str, str],
    shared: dict[str, str], fragment: str,
) -> None:
    """A floating, drifted or mismatched package stops the script."""
    with pytest.raises(script.LockError, match=fragment):
        script.check_closure(closure, freeze, shared)


def test_render_is_sorted_and_deterministic(script: ModuleType) -> None:
    """Same input, same bytes; pins sorted."""
    closure = {"rich": "15.0.0", "duckdb": "1.5.3"}
    first = script.render_lock(closure, "label")
    assert first == script.render_lock(dict(reversed(list(closure.items()))), "label")
    body = [line for line in first.splitlines() if line and not line.startswith("#")]
    assert body == ["duckdb==1.5.3", "rich==15.0.0"]
    assert "# Source environment: label" in first
