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

"""Provider API keys, read through :mod:`bamboo.credentials`.

Each provider client reads its key when it builds its SDK client, which happens
once per process.  A rotated key file is therefore picked up at the next
restart, not at the next request: the SDK client holds the key it was given.
"""
from __future__ import annotations

from bamboo.credentials import FILE_SUFFIX, SecretFileError, get_secret
from bamboo.llm.exceptions import LLMConfigError


def optional_api_key(env_name: str, provider: str) -> str | None:
    """Return a provider's API key, or ``None`` when none is configured.

    Args:
        env_name: The key's variable name, e.g. ``OPENAI_COMPAT_API_KEY``.
        provider: Provider label for the error message, e.g. ``OpenAI-compatible``.

    Returns:
        The key, or ``None`` when neither ``<env_name>_FILE`` nor
        ``<env_name>`` is set.

    Raises:
        LLMConfigError: When ``<env_name>_FILE`` is set but unusable.  The
            message names the path and the failure, never the content.
    """
    try:
        return get_secret(env_name)
    except SecretFileError as exc:
        raise LLMConfigError(f"{provider} API key: {exc}") from None


def required_api_key(env_name: str, provider: str) -> str:
    """Return a provider's API key, raising when none is configured.

    Args:
        env_name: The key's variable name, e.g. ``ANTHROPIC_API_KEY``.
        provider: Provider label for the error message, e.g. ``Anthropic``.

    Returns:
        The key.

    Raises:
        LLMConfigError: When no key is configured, or when
            ``<env_name>_FILE`` is set but unusable.
    """
    key = optional_api_key(env_name, provider)
    if not key:
        raise LLMConfigError(
            f"{provider} API key not found.  Set {env_name}{FILE_SUFFIX} to the "
            f"path of a file holding it, or set {env_name}."
        )
    return key
