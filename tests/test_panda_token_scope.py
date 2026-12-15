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

"""Where the BigPanDA token may go, and what a login page looks like (M-11).

Every assertion runs against all three copies of the HTTP helpers and both
caches, because the copies are kept in step by hand.
"""
from __future__ import annotations

import importlib
import logging
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

TOKEN: str = "tok-Value-91c3e0"

_HTTP_MODULES: tuple[str, ...] = (
    "bamboo.tools._panda_http",
    "askpanda_atlas._fallback_http",
    "askpanda_epic._fallback_http",
)
_CACHE_MODULES: tuple[str, ...] = ("askpanda_atlas._cache", "askpanda_epic._cache")

_ACCEPTED: tuple[str, ...] = (
    "https://bigpanda.cern.ch/filebrowser/?pandaid=1&json",
    "https://bigpanda.cern.ch/filebrowser/?pandaid=1&json&filename=pilotlog.txt",
    "https://bigpanda.cern.ch//media/filebrowser/806f/tarball/pilotlog.txt",
    "https://BIGPANDA.cern.ch:443/filebrowser/?pandaid=1&json",
    "https://bigpanda.cern.ch/job?pandaid=1&json",                      # job metadata (E1)
    "https://bigpanda.cern.ch/task/2/?json",                            # task metadata (E1)
    "https://bigpanda.cern.ch/jobs/?jeditaskid=2&json",                 # task's job list (E1)
)
_REJECTED: tuple[str, ...] = (
    "http://bigpanda.cern.ch/filebrowser/?pandaid=1&json",              # not https
    "https://bigpanda.cern.ch.example.org/filebrowser/?pandaid=1",      # suffix host
    "https://bigpanda.cern.ch@example.org/filebrowser/?pandaid=1",      # userinfo trick
    "https://example.org/filebrowser/?pandaid=1&json",                  # other host
    "https://auth.cern.ch/media/x",                                     # SSO host
    "https://bigpanda.cern.ch:8443/filebrowser/?pandaid=1",             # other port
    "https://bigpanda.cern.ch:notaport/filebrowser/",                   # malformed
)


def _module(name: str) -> Any:
    """Import a module by name.

    Args:
        name: Dotted module name.

    Returns:
        The module.
    """
    return importlib.import_module(name)


@pytest.fixture(autouse=True)
def _token(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configure a token from the environment, default scheme.

    Args:
        monkeypatch: pytest fixture.
    """
    monkeypatch.delenv("PANDA_MONITOR_TOKEN_FILE", raising=False)
    monkeypatch.setenv("PANDA_MONITOR_TOKEN", TOKEN)
    monkeypatch.delenv("PANDA_MONITOR_TOKEN_SCHEME", raising=False)


@pytest.mark.parametrize("module_name", _HTTP_MODULES)
@pytest.mark.parametrize("url", _ACCEPTED)
def test_token_sent_to_every_bigpanda_endpoint(module_name: str, url: str) -> None:
    """HTTPS, exact host, default port, any path: the header is added."""
    assert _module(module_name).panda_monitor_headers(url) == {"Authorization": f"Token {TOKEN}"}


@pytest.mark.parametrize("module_name", _HTTP_MODULES)
@pytest.mark.parametrize("url", _REJECTED)
def test_token_withheld_everywhere_else(module_name: str, url: str) -> None:
    """Any other scheme, host or port gets no header."""
    module = _module(module_name)
    assert module.url_needs_token(url) is False
    assert module.panda_monitor_headers(url) == {}


@pytest.mark.parametrize("module_name", _HTTP_MODULES)
def test_base_url_override_does_not_move_the_token(
    module_name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pointing PANDA_BASE_URL elsewhere does not take the token with it."""
    module = _module(module_name)
    monkeypatch.setenv("PANDA_BASE_URL", "https://bigpanda.example.org")
    url = f"{module.get_base_url()}/filebrowser/?pandaid=1&json"
    assert module.panda_monitor_headers(url) == {}


_HTML_BODIES: tuple[str, ...] = (
    "<!DOCTYPE html><html><head><title>CERN Single Sign-On</title>",
    "﻿\n  <!doctype HTML>\n<html>",
    "<html lang='en'><body>Log in</body></html>",
    "\r\n\t<HTML>",
)
_NOT_HTML: tuple[str, ...] = (
    '{"error": "No token provided"}',
    "2026-12-11 10:00:00 | INFO | pilot started\n<html> appears later in the log",
    "",
    "   ",
    "<htmlish>",
)


@pytest.mark.parametrize("module_name", _HTTP_MODULES)
@pytest.mark.parametrize("body", _HTML_BODIES)
def test_html_documents_are_recognised(module_name: str, body: str) -> None:
    """Doctype or ``<html>`` at the start, any case, after BOM and whitespace."""
    assert _module(module_name).is_html_page(body) is True


@pytest.mark.parametrize("module_name", _HTTP_MODULES)
@pytest.mark.parametrize("body", _NOT_HTML)
def test_json_and_logs_are_not_html(module_name: str, body: str) -> None:
    """JSON, a log mentioning ``<html>`` later, and blanks are not pages."""
    assert _module(module_name).is_html_page(body) is False


def _response(status: int, ctype: str, text: str, json_value: Any = None) -> MagicMock:
    """Build a fake ``requests`` response.

    Args:
        status: HTTP status.
        ctype: Content-Type header.
        text: Body.
        json_value: What ``.json()`` returns; ``None`` makes it raise.

    Returns:
        The mock.
    """
    resp = MagicMock()
    resp.status_code = status
    resp.headers = {"content-type": ctype}
    resp.text = text
    if json_value is None:
        resp.json.side_effect = ValueError("not JSON")
    else:
        resp.json.return_value = json_value
    resp.raise_for_status = MagicMock()
    return resp


@pytest.mark.parametrize("module_name", _HTTP_MODULES)
def test_fetch_jsonish_names_a_login_page(
    module_name: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A 200 login page yields no JSON and a warning that names the token."""
    caplog.set_level(logging.DEBUG)
    module = _module(module_name)
    page = _response(200, "text/html; charset=utf-8", _HTML_BODIES[0])
    with patch.object(module.requests, "get", return_value=page):
        status, _ctype, _text, payload = module.fetch_jsonish("https://bigpanda.cern.ch/job?pandaid=1&json")
    assert (status, payload) == (200, None)
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1 and "PANDA_MONITOR_TOKEN" in warnings[0] and "login page" in warnings[0]
    assert all(TOKEN not in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("module_name", _HTTP_MODULES)
def test_fetch_jsonish_still_parses_json(module_name: str) -> None:
    """Ordinary JSON is unaffected."""
    module = _module(module_name)
    ok = _response(200, "application/json", '{"job": {}}', {"job": {}})
    with patch.object(module.requests, "get", return_value=ok):
        assert module.fetch_jsonish("https://bigpanda.cern.ch/job?pandaid=1&json")[3] == {"job": {}}


@pytest.mark.parametrize("module_name", _CACHE_MODULES)
def test_log_login_page_is_a_failure_and_not_cached(module_name: str) -> None:
    """A 200 login page is not a log: no text, the reason, and no caching."""
    cache = _module(module_name)
    cache.clear()
    url = "https://bigpanda.cern.ch/filebrowser/?pandaid=7&json&filename=pilotlog.txt"
    page = _response(200, "text/html", _HTML_BODIES[0])
    with patch("requests.get", return_value=page) as call:
        first = cache.cached_fetch_log_detailed(url)
        second = cache.cached_fetch_log_detailed(url)
    assert first.text is None and first.status == 200
    assert "login page" in first.reason and "PANDA_MONITOR_TOKEN" in first.reason
    assert second.text is None
    assert call.call_count == 2, "a login page must not be cached"
    assert cache.last_log_failure(url).reason == first.reason
    cache.clear()


@pytest.mark.parametrize("module_name", _CACHE_MODULES)
def test_plain_log_served_as_text_html_is_accepted(module_name: str) -> None:
    """Django's default ``text/html`` type on a plain log does not reject it."""
    cache = _module(module_name)
    cache.clear()
    url = "https://bigpanda.cern.ch/filebrowser/?pandaid=8&json&filename=pilotlog.txt"
    log = "2026-12-11 10:00:00 | INFO | pilot started\n"
    with patch("requests.get", return_value=_response(200, "text/html; charset=utf-8", log)):
        assert cache.cached_fetch_log_detailed(url).text == log
    cache.clear()
