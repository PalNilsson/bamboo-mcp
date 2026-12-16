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

"""The OpenSearch client says when its CA file is missing (C11).

Without the file, opensearch-py verifies against certifi, which has no CERN
CA; the TLS error that follows ("self-signed certificate in certificate
chain") does not name the setting.  On aipanda033 that hid a missing CA bundle
in every 'docker exec'.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Iterator
from unittest.mock import MagicMock, patch

import pytest

from bamboo.llm import opensearch_client


@pytest.fixture()
def fake_sdk() -> Iterator[MagicMock]:
    """Replace opensearch-py with a mock and reset the warn-once state.

    Yields:
        The mock ``OpenSearch`` class.
    """
    module = MagicMock()
    opensearch_client._warned_missing_ca.clear()  # pylint: disable=protected-access
    with patch.dict(sys.modules, {"opensearchpy": module}):
        yield module.OpenSearch
    opensearch_client._warned_missing_ca.clear()  # pylint: disable=protected-access


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the client's warning messages.

    Args:
        caplog: pytest's log capture.

    Returns:
        Rendered WARNING messages from the client's logger.
    """
    return [r.getMessage() for r in caplog.records
            if r.name == opensearch_client.__name__ and r.levelno == logging.WARNING]


def test_existing_ca_is_used_silently(
    fake_sdk: MagicMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A CA file that exists is passed to the client, with no warning."""
    ca = tmp_path / "bundle.pem"
    ca.write_text("pem", encoding="utf-8")
    monkeypatch.setenv("ASKPANDA_OPENSEARCH_CA", str(ca))
    monkeypatch.delenv("ASKPANDA_OPENSEARCH_VERIFY_CERTS", raising=False)
    caplog.set_level(logging.WARNING)
    opensearch_client.create_os_client("pw")
    assert fake_sdk.call_args.kwargs["ca_certs"] == str(ca)
    assert not _warnings(caplog)


def test_missing_ca_from_env_warns_once_naming_it(
    fake_sdk: MagicMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A configured CA that does not exist is named, once, and not passed on."""
    missing = str(tmp_path / "missing.pem")
    monkeypatch.setenv("ASKPANDA_OPENSEARCH_CA", missing)
    monkeypatch.delenv("ASKPANDA_OPENSEARCH_VERIFY_CERTS", raising=False)
    caplog.set_level(logging.WARNING)
    for _ in range(3):
        opensearch_client.create_os_client("pw")
    assert "ca_certs" not in fake_sdk.call_args.kwargs
    warnings = _warnings(caplog)
    assert len(warnings) == 1
    assert missing in warnings[0] and "(ASKPANDA_OPENSEARCH_CA)" in warnings[0]
    assert "pw" not in warnings[0]


def test_missing_default_ca_says_default(
    fake_sdk: MagicMock, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With the variable unset, the warning names the built-in default."""
    monkeypatch.delenv("ASKPANDA_OPENSEARCH_CA", raising=False)
    monkeypatch.delenv("ASKPANDA_OPENSEARCH_VERIFY_CERTS", raising=False)
    monkeypatch.setattr(opensearch_client, "DEFAULT_CA", "/nonexistent/CERN-bundle.pem")
    caplog.set_level(logging.WARNING)
    opensearch_client.create_os_client("pw")
    warnings = _warnings(caplog)
    assert len(warnings) == 1 and "the default ASKPANDA_OPENSEARCH_CA" in warnings[0]


def test_no_warning_when_verification_is_off(
    fake_sdk: MagicMock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """With verification off the CA is irrelevant, so nothing is said."""
    monkeypatch.setenv("ASKPANDA_OPENSEARCH_CA", str(tmp_path / "missing.pem"))
    monkeypatch.setenv("ASKPANDA_OPENSEARCH_VERIFY_CERTS", "false")
    caplog.set_level(logging.WARNING)
    opensearch_client.create_os_client("pw")
    assert fake_sdk.call_args.kwargs["verify_certs"] is False
    assert not _warnings(caplog)
