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

"""Tests for :mod:`bamboo.credentials` and the call sites that use it (M-9).

The rule under test: ``<NAME>_FILE`` wins and is then the only source;
``$<NAME>`` is read otherwise; the value never reaches a log record or an
exception message.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
import os
from pathlib import Path
from typing import Any, Iterator

import pytest

from bamboo import credentials
from bamboo.credentials import SecretFileError, get_secret, secret_configured
from bamboo.llm.types import ModelSpec

#: A value that cannot occur in any log line or message by accident.
SECRET: str = "s3cr3t-Value-7f1d9c"
OTHER: str = "env-Value-0b6a2e"


@pytest.fixture(autouse=True)
def _fresh_log_state() -> Iterator[None]:
    """Make each test see the "logged once" state from scratch.

    Yields:
        None.
    """
    credentials.reset_logged_sources()
    yield
    credentials.reset_logged_sources()


@pytest.fixture()
def all_logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    """Capture every logger at DEBUG, including third-party ones.

    Args:
        caplog: pytest's log capture.

    Returns:
        The capture fixture, set to DEBUG on the root logger.
    """
    caplog.set_level(logging.DEBUG)
    return caplog


def _write(path: Path, text: str) -> str:
    """Write *text* to *path* and return the path as a string.

    Args:
        path: File to write.
        text: Content.

    Returns:
        ``str(path)``.
    """
    path.write_text(text, encoding="utf-8")
    return str(path)


def _assert_never_seen(caplog: pytest.LogCaptureFixture, *texts: str) -> None:
    """Assert that no captured record contains any of *texts*.

    Args:
        caplog: The capture fixture.
        *texts: Strings that must not appear.
    """
    for record in caplog.records:
        rendered = record.getMessage()
        for text in texts:
            assert text not in rendered, f"secret leaked into {record.name}: {rendered!r}"


# ---------------------------------------------------------------------------
# get_secret: the rule
# ---------------------------------------------------------------------------


def test_file_wins_over_environment(tmp_path: Path, all_logs: pytest.LogCaptureFixture) -> None:
    """With both set, the file's value is returned and the source says so."""
    env = {"X_KEY_FILE": _write(tmp_path / "k", SECRET), "X_KEY": OTHER}
    assert get_secret("X_KEY", env) == SECRET
    sources = [r.getMessage() for r in all_logs.records if r.name == "bamboo.credentials"]
    assert sources == [f"Secret X_KEY: from file {tmp_path / 'k'} ($X_KEY is also set and is ignored)"]
    _assert_never_seen(all_logs, SECRET, OTHER)


def test_environment_used_when_no_file(all_logs: pytest.LogCaptureFixture) -> None:
    """Without ``_FILE`` the environment value is returned, stripped."""
    assert get_secret("X_KEY", {"X_KEY": f"  {OTHER}\n"}) == OTHER
    assert [r.getMessage() for r in all_logs.records] == ["Secret X_KEY: from $X_KEY"]


@pytest.mark.parametrize("env", [{}, {"X_KEY": ""}, {"X_KEY": "  \n"}, {"X_KEY_FILE": "  "}])
def test_unset_or_blank_is_none(env: dict[str, str]) -> None:
    """Unset, empty and whitespace-only all mean "no secret"."""
    assert get_secret("X_KEY", env) is None


def test_file_content_is_stripped(tmp_path: Path) -> None:
    """A trailing newline, as ``echo`` writes it, is not part of the secret."""
    env = {"X_KEY_FILE": _write(tmp_path / "k", f"\n  {SECRET}  \n\n")}
    assert get_secret("X_KEY", env) == SECRET


def test_path_is_stripped(tmp_path: Path) -> None:
    """Whitespace around the configured path is ignored."""
    env = {"X_KEY_FILE": f"  {_write(tmp_path / 'k', SECRET)}  "}
    assert get_secret("X_KEY", env) == SECRET


def test_file_reread_on_every_call(tmp_path: Path) -> None:
    """A rotated file is used by the next call, with no restart."""
    path = tmp_path / "k"
    env = {"X_KEY_FILE": _write(path, SECRET)}
    assert get_secret("X_KEY", env) == SECRET
    _write(path, OTHER)
    assert get_secret("X_KEY", env) == OTHER


def _broken(tmp_path: Path, kind: str) -> tuple[str, str]:
    """Create a broken secret file of the given kind.

    Args:
        tmp_path: Directory to create it in.
        kind: ``missing``, ``empty``, ``blank``, ``directory`` or ``binary``.

    Returns:
        ``(path, expected_reason)``.
    """
    path = tmp_path / "k"
    if kind == "missing":
        return str(path), "file not found"
    if kind == "empty":
        return _write(path, ""), "the file is empty"
    if kind == "blank":
        return _write(path, " \n\t\n"), "the file is empty"
    if kind == "directory":
        path.mkdir()
        return str(path), "it is a directory"
    path.write_bytes(b"\xff\xfe" + SECRET.encode())
    return str(path), "not UTF-8 text"


@pytest.mark.parametrize("kind", ["missing", "empty", "blank", "directory", "binary"])
def test_broken_file_raises_and_never_falls_back(
    tmp_path: Path, kind: str, all_logs: pytest.LogCaptureFixture
) -> None:
    """A set but unusable file raises, even when the environment has a value."""
    path, reason = _broken(tmp_path, kind)
    env = {"X_KEY_FILE": path, "X_KEY": OTHER}
    with pytest.raises(SecretFileError) as info:
        get_secret("X_KEY", env)
    assert info.value.name == "X_KEY"
    assert info.value.path == path
    assert info.value.reason == reason
    message = str(info.value)
    assert path in message and reason in message
    assert SECRET not in message and OTHER not in message
    # Raised outside the except clauses: no chained exception can carry content.
    assert info.value.__cause__ is None and info.value.__context__ is None
    _assert_never_seen(all_logs, SECRET, OTHER)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads files regardless of mode")
def test_unreadable_file(tmp_path: Path) -> None:
    """Permission denied is reported as such."""
    path = tmp_path / "k"
    _write(path, SECRET)
    path.chmod(0)
    try:
        with pytest.raises(SecretFileError, match="permission denied"):
            get_secret("X_KEY", {"X_KEY_FILE": str(path)})
    finally:
        path.chmod(0o600)


def test_source_logged_once_per_process(tmp_path: Path, all_logs: pytest.LogCaptureFixture) -> None:
    """Repeated reads log the source once, and a change of source again."""
    env = {"X_KEY": OTHER}
    for _ in range(3):
        get_secret("X_KEY", env)
    env = {"X_KEY_FILE": _write(tmp_path / "k", SECRET)}
    for _ in range(3):
        get_secret("X_KEY", env)
    messages = [r.getMessage() for r in all_logs.records if r.name == "bamboo.credentials"]
    assert messages == ["Secret X_KEY: from $X_KEY", f"Secret X_KEY: from file {tmp_path / 'k'}"]


@pytest.mark.parametrize("name", sorted(credentials.RESERVED_NAMES) + [""])
def test_reserved_and_empty_names_refused(name: str) -> None:
    """Names with their own ``_FILE`` format cannot be read generically."""
    with pytest.raises(ValueError):
        get_secret(name, {})
    with pytest.raises(ValueError):
        secret_configured(name, {})


def test_secret_configured_does_not_read_the_file(tmp_path: Path) -> None:
    """A configured but missing file counts as configured."""
    assert secret_configured("X_KEY", {"X_KEY_FILE": str(tmp_path / "missing")})
    assert secret_configured("X_KEY", {"X_KEY": OTHER})
    assert not secret_configured("X_KEY", {"X_KEY": " ", "X_KEY_FILE": ""})


def test_reads_process_environment_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``environ=None`` means :data:`os.environ`."""
    monkeypatch.setenv("X_KEY_FILE", _write(tmp_path / "k", SECRET))
    assert get_secret("X_KEY") == SECRET


# ---------------------------------------------------------------------------
# Call sites
# ---------------------------------------------------------------------------

_PROVIDERS: list[tuple[str, str, str, str]] = [
    ("bamboo.llm.providers.anthropic_client", "AnthropicLLMClient", "ANTHROPIC_API_KEY", "_get_client"),
    ("bamboo.llm.providers.openai_client", "OpenAILLMClient", "OPENAI_API_KEY", "_get_client"),
    ("bamboo.llm.providers.gemini_client", "GeminiLLMClient", "GEMINI_API_KEY", "_get_genai"),
    ("bamboo.llm.providers.mistral_client", "MistralLLMClient", "MISTRAL_API_KEY", "_get_client"),
]


def _client_class(module_name: str, class_name: str) -> Any:
    """Import a provider client class.

    Args:
        module_name: Module path.
        class_name: Class name.

    Returns:
        The class.
    """
    return getattr(importlib.import_module(module_name), class_name)


@pytest.mark.parametrize(("module_name", "class_name", "env_name", "getter"), _PROVIDERS)
def test_provider_missing_key_names_both_variables(
    module_name: str, class_name: str, env_name: str, getter: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No key at all: the error names ``<NAME>_FILE`` and ``<NAME>``."""
    from bamboo.llm.exceptions import LLMConfigError

    monkeypatch.delenv(env_name, raising=False)
    monkeypatch.delenv(env_name + "_FILE", raising=False)
    client = _client_class(module_name, class_name)(ModelSpec(provider="test", model="m"))
    with pytest.raises(LLMConfigError) as info:
        asyncio.run(getattr(client, getter)())
    assert f"{env_name}_FILE" in str(info.value) and env_name in str(info.value)


@pytest.mark.parametrize(("module_name", "class_name", "env_name", "getter"), _PROVIDERS)
def test_provider_broken_key_file_is_a_config_error(
    module_name: str, class_name: str, env_name: str, getter: str,
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """A broken key file is an ``LLMConfigError`` naming the path, not the env value."""
    from bamboo.llm.exceptions import LLMConfigError

    monkeypatch.setenv(env_name, OTHER)
    monkeypatch.setenv(env_name + "_FILE", str(tmp_path / "missing"))
    client = _client_class(module_name, class_name)(ModelSpec(provider="test", model="m"))
    with pytest.raises(LLMConfigError) as info:
        asyncio.run(getattr(client, getter)())
    assert str(tmp_path / "missing") in str(info.value)
    assert OTHER not in str(info.value)


def test_anthropic_key_comes_from_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The SDK client is built with the file's key, not the environment's."""
    pytest.importorskip("anthropic")
    from bamboo.llm.providers.anthropic_client import AnthropicLLMClient

    monkeypatch.setenv("ANTHROPIC_API_KEY", OTHER)
    monkeypatch.setenv("ANTHROPIC_API_KEY_FILE", _write(tmp_path / "k", SECRET))
    client = AnthropicLLMClient(ModelSpec(provider="test", model="m"))
    sdk = asyncio.run(client._get_client())  # pylint: disable=protected-access
    assert sdk.api_key == SECRET


def test_openai_compat_key_from_file_and_none_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The gateway key comes from its file; without one the SDK gets ``none``."""
    pytest.importorskip("openai")
    from bamboo.llm.providers.openai_compat_client import OpenAICompatLLMClient

    monkeypatch.setenv("ASKPANDA_OPENAI_COMPAT_BASE_URL", "https://gateway.invalid/v1")
    monkeypatch.delenv("OPENAI_COMPAT_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_COMPAT_API_KEY_FILE", _write(tmp_path / "k", SECRET))
    client = OpenAICompatLLMClient(ModelSpec(provider="test", model="m"))
    assert asyncio.run(client._get_client()).api_key == SECRET  # pylint: disable=protected-access

    monkeypatch.delenv("OPENAI_COMPAT_API_KEY_FILE")
    client = OpenAICompatLLMClient(ModelSpec(provider="test", model="m"))
    assert asyncio.run(client._get_client()).api_key == "none"  # pylint: disable=protected-access


def test_opensearch_password_from_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The OpenSearch read password is taken from its file."""
    seen: list[str] = []
    monkeypatch.setattr(
        "bamboo.llm.opensearch_client.create_os_client", lambda password: seen.append(password)
    )
    monkeypatch.delenv("ASKPANDA_OPENSEARCH", raising=False)
    monkeypatch.setenv("ASKPANDA_OPENSEARCH_FILE", _write(tmp_path / "k", SECRET))
    from askpanda_atlas import harvester_timeseries_impl, job_stats_impl

    harvester_timeseries_impl.create_os_client()
    job_stats_impl._create_os_client()  # pylint: disable=protected-access
    assert seen == [SECRET, SECRET]


def test_opensearch_broken_file_does_not_fall_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A broken password file raises even with the variable set."""
    monkeypatch.setenv("ASKPANDA_OPENSEARCH", OTHER)
    monkeypatch.setenv("ASKPANDA_OPENSEARCH_FILE", str(tmp_path / "missing"))
    from askpanda_atlas import job_stats_impl

    with pytest.raises(SecretFileError):
        job_stats_impl._create_os_client()  # pylint: disable=protected-access


def test_prompt_log_enabled_by_file_and_reads_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Prompt logging is on when only the file is configured, and uses it."""
    from bamboo.llm import prompt_log

    seen: list[str] = []
    monkeypatch.setattr(
        "bamboo.llm.opensearch_client.create_os_client", lambda password: seen.append(password)
    )
    monkeypatch.delenv("BAMBOO_OPENSEARCH_PROMPTLOG", raising=False)
    monkeypatch.delenv("BAMBOO_OPENSEARCH_PROMPTLOG_FILE", raising=False)
    assert not prompt_log._is_logging_enabled()  # pylint: disable=protected-access
    monkeypatch.setenv("BAMBOO_OPENSEARCH_PROMPTLOG_FILE", _write(tmp_path / "k", SECRET))
    assert prompt_log._is_logging_enabled()  # pylint: disable=protected-access
    prompt_log._create_os_client()  # pylint: disable=protected-access
    assert seen == [SECRET]


_HTTP_MODULES: tuple[str, ...] = (
    "bamboo.tools._panda_http",
    "askpanda_atlas._fallback_http",
    "askpanda_epic._fallback_http",
)

_FILEBROWSER: str = "https://bigpanda.cern.ch/filebrowser/?pandaid=1&json"


@pytest.mark.parametrize("module_name", _HTTP_MODULES)
def test_monitor_token_from_file_in_every_copy(
    module_name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Every copy of the BigPanDA helpers sends the file's token."""
    module = importlib.import_module(module_name)
    monkeypatch.setenv("PANDA_MONITOR_TOKEN", OTHER)
    monkeypatch.setenv("PANDA_MONITOR_TOKEN_FILE", _write(tmp_path / "t", SECRET))
    monkeypatch.delenv("PANDA_MONITOR_TOKEN_SCHEME", raising=False)
    assert module.panda_monitor_headers(_FILEBROWSER) == {"Authorization": f"Token {SECRET}"}


@pytest.mark.parametrize("module_name", _HTTP_MODULES)
def test_broken_monitor_token_file_sends_nothing_and_logs_once(
    module_name: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
    all_logs: pytest.LogCaptureFixture,
) -> None:
    """A broken token file sends no header (never the env value), logged once."""
    module = importlib.import_module(module_name)
    module._reported_token_errors.clear()  # pylint: disable=protected-access
    monkeypatch.setenv("PANDA_MONITOR_TOKEN", OTHER)
    monkeypatch.setenv("PANDA_MONITOR_TOKEN_FILE", str(tmp_path / "missing"))
    for _ in range(3):
        assert module.panda_monitor_headers(_FILEBROWSER) == {}
    errors = [r for r in all_logs.records if r.levelno == logging.ERROR and r.name == module_name]
    assert len(errors) == 1
    assert str(tmp_path / "missing") in errors[0].getMessage()
    _assert_never_seen(all_logs, OTHER)


def test_superuser_password_from_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The UIs' superuser password honours the file."""
    from interfaces.shared.superuser_guard import superuser_password

    monkeypatch.setenv("BAMBOO_SUPERUSER_PASSWORD", OTHER)
    monkeypatch.setenv("BAMBOO_SUPERUSER_PASSWORD_FILE", _write(tmp_path / "p", SECRET))
    assert superuser_password() == SECRET
    monkeypatch.delenv("BAMBOO_SUPERUSER_PASSWORD_FILE")
    assert superuser_password() == OTHER
    monkeypatch.delenv("BAMBOO_SUPERUSER_PASSWORD")
    assert superuser_password() == ""
