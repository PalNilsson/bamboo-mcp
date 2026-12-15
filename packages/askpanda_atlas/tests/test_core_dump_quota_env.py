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

"""The core-analysis quota uses the variable core-reaper reads (M-13).

core-reaper in bamboo-mcp-services reads ``BAMBOO_CORE_ANALYSIS_QUOTA_BYTES``;
this server used to read ``BAMBOO_CORE_ANALYSIS_MAX_BYTES``, so setting one
left the two services disagreeing.  The constants are pinned here because the
reaper mirrors them by hand.
"""
from __future__ import annotations

import logging
from typing import Iterator

import pytest

from askpanda_atlas import core_dump_analysis_impl as impl  # type: ignore[import]

NEW: str = "BAMBOO_CORE_ANALYSIS_QUOTA_BYTES"
OLD: str = "BAMBOO_CORE_ANALYSIS_MAX_BYTES"


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Unset both variables and forget logged warnings.

    Args:
        monkeypatch: pytest fixture.

    Yields:
        None.
    """
    monkeypatch.delenv(NEW, raising=False)
    monkeypatch.delenv(OLD, raising=False)
    impl._quota_warnings.clear()  # pylint: disable=protected-access
    yield
    impl._quota_warnings.clear()  # pylint: disable=protected-access


def test_names_match_core_reaper() -> None:
    """The variable name and shared constants are the ones core-reaper mirrors."""
    assert impl.ENV_QUOTA == NEW
    assert impl.DEFAULT_QUOTA_BYTES == 50 * 1024 ** 3
    assert impl.DEFAULT_ROOT == "/tmp/bamboo/core-analysis"
    assert (impl.MANIFEST_NAME, impl.LOCK_NAME, impl.MANIFEST_VERSION) == (
        ".bamboo-core-analysis.json", ".busy.lock", 1,
    )


def test_default_when_unset(caplog: pytest.LogCaptureFixture) -> None:
    """Neither set: 50 GiB, no warning."""
    caplog.set_level(logging.WARNING)
    assert impl.quota_bytes() == impl.DEFAULT_QUOTA_BYTES
    assert not caplog.records


def test_new_name_is_read(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """The shared name sets the quota, silently."""
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv(NEW, "1000")
    assert impl.quota_bytes() == 1000
    assert not caplog.records


def test_old_name_still_works_with_one_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The former name alone is honoured, with one deprecation warning."""
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv(OLD, "2000")
    assert [impl.quota_bytes() for _ in range(3)] == [2000, 2000, 2000]
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1 and NEW in warnings[0] and "deprecated" in warnings[0]


def test_new_name_wins_over_old(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    """Both set: the shared name wins and the other is reported as ignored."""
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv(NEW, "1000")
    monkeypatch.setenv(OLD, "2000")
    assert impl.quota_bytes() == 1000
    assert impl.quota_bytes() == 1000
    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1 and "ignored" in warnings[0]


@pytest.mark.parametrize("value", ["abc", "0", "-5"])
def test_invalid_new_value_falls_back_to_default(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unusable value means the default, as for the other settings."""
    monkeypatch.setenv(NEW, value)
    assert impl.quota_bytes() == impl.DEFAULT_QUOTA_BYTES
