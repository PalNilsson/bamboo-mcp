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

"""Read a secret from a mounted file or from the environment (M-9).

Every secret the server uses is read through :func:`get_secret`, with one rule:

1. If ``<NAME>_FILE`` is set, the secret is the content of that file, with
   surrounding whitespace stripped.  The file is the **only** source then: if
   it is missing, unreadable or empty, :class:`SecretFileError` is raised and
   ``$<NAME>`` is *not* consulted.  A silent fallback would hide a broken
   mount behind a stale value left in the environment.
2. Otherwise the secret is ``$<NAME>``, stripped.  Empty counts as unset.

The file form is how secrets are supplied in the container: on aipanda033 the
host directory ``/etc/bamboo/secrets`` is mounted read-only at
``/run/secrets/bamboo``, and in Kubernetes a Secret will be mounted at the
same path.  The environment form remains for development shells.

The file is re-read on every call, so a rotated secret is picked up by the
next call that asks for it without a restart.  Whether that is the next
request depends on the caller: the BigPanDA token is asked for per request,
an LLM SDK client is built once and keeps the key it was given.

Which source was used is logged once per process and secret, at INFO.  The
value never is: not in a log record, not in an exception message.

Two names are excluded because their ``_FILE`` variable already means
something else (see :data:`RESERVED_NAMES`).
"""
from __future__ import annotations

import logging
import os
import threading
from pathlib import Path
from typing import Mapping

logger: logging.Logger = logging.getLogger(__name__)

#: Suffix of the variable that names a secret's file.
FILE_SUFFIX: str = "_FILE"

#: Secrets whose ``<NAME>_FILE`` variable predates this module and has a
#: different format, so the generic rule must not be applied to them:
#:
#: - ``PANDA_MCP_TOKEN_FILE`` is a JSON token cache with an ``id_token`` field,
#:   written by ``get-panda-token``.
#: - ``BAMBOO_MCP_TOKENS_FILE`` is the server's ``client_id: token`` list.
#:
#: Both are already files, which is what this module exists to provide.
RESERVED_NAMES: frozenset[str] = frozenset({"PANDA_MCP_TOKEN", "BAMBOO_MCP_TOKENS"})

_logged_lock: threading.Lock = threading.Lock()
_logged: set[tuple[str, str]] = set()


class SecretFileError(RuntimeError):
    """A secret's file is configured but cannot supply a value.

    The message names the variable, the path and the kind of failure.  It never
    contains any part of the file's content.

    Attributes:
        name: The secret's name, e.g. ``ANTHROPIC_API_KEY``.
        path: The path ``<NAME>_FILE`` points at.
        reason: Short description of the failure, e.g. ``file not found``.
    """

    def __init__(self, name: str, path: str, reason: str) -> None:
        """Build the error.

        Args:
            name: The secret's name.
            path: The configured file path.
            reason: Short description of the failure.
        """
        self.name: str = name
        self.path: str = path
        self.reason: str = reason
        super().__init__(
            f"{name}{FILE_SUFFIX} points at {path}, which cannot be used: "
            f"{reason}.  ${name} is not consulted while {name}{FILE_SUFFIX} is set."
        )


def _environ(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    """Return the mapping to read, defaulting to the process environment.

    Args:
        environ: Explicit mapping, or ``None`` for :data:`os.environ`.

    Returns:
        The mapping to read from.
    """
    return os.environ if environ is None else environ


def _check_name(name: str) -> None:
    """Refuse names that cannot be handled by the generic rule.

    Args:
        name: The secret's name.

    Raises:
        ValueError: For an empty name or one of :data:`RESERVED_NAMES`.
    """
    if not name:
        raise ValueError("secret name must not be empty")
    if name in RESERVED_NAMES:
        raise ValueError(
            f"{name} has its own {name}{FILE_SUFFIX} format and is not read "
            f"through bamboo.credentials"
        )


def _log_source_once(name: str, source: str) -> None:
    """Log where a secret came from, once per process, name and source.

    Args:
        name: The secret's name.
        source: Human-readable source, e.g. ``file /run/secrets/bamboo/x``.
    """
    key = (name, source)
    with _logged_lock:
        if key in _logged:
            return
        _logged.add(key)
    logger.info("Secret %s: from %s", name, source)


def reset_logged_sources() -> None:
    """Forget which sources have been logged, so they are logged again.

    For tests.

    Returns:
        None.
    """
    with _logged_lock:
        _logged.clear()


def _read_secret_file(name: str, path: str) -> str:
    """Read and strip a secret file, converting every failure to one error.

    Args:
        name: The secret's name, for the error message.
        path: The file to read.

    Returns:
        The stripped, non-empty content.

    Raises:
        SecretFileError: When the file is missing, unreadable, not UTF-8 text
            or empty after stripping.  The original exception is not chained:
            a decoding error's text would quote bytes of the secret.
    """
    reason: str
    try:
        raw = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        reason = "file not found"
    except IsADirectoryError:
        reason = "it is a directory"
    except PermissionError:
        reason = "permission denied"
    except UnicodeDecodeError:
        reason = "not UTF-8 text"
    except OSError as exc:
        reason = f"{type(exc).__name__} (errno {exc.errno})"
    else:
        value = raw.strip()
        if value:
            return value
        reason = "the file is empty"
    raise SecretFileError(name, path, reason)


def secret_file_path(name: str, environ: Mapping[str, str] | None = None) -> str:
    """Return the configured ``<NAME>_FILE`` path, or an empty string.

    Args:
        name: The secret's name.
        environ: Mapping to read, or ``None`` for :data:`os.environ`.

    Returns:
        The stripped path, or ``""`` when the variable is unset or blank.
    """
    return (_environ(environ).get(name + FILE_SUFFIX) or "").strip()


def secret_configured(name: str, environ: Mapping[str, str] | None = None) -> bool:
    """Report whether a secret is configured, without reading a file.

    Configured is not the same as usable: a ``<NAME>_FILE`` pointing at a
    missing file counts as configured, so that a feature switched on by the
    secret fails loudly when it reads it instead of quietly turning itself off.

    Args:
        name: The secret's name.
        environ: Mapping to read, or ``None`` for :data:`os.environ`.

    Returns:
        ``True`` when ``<NAME>_FILE`` or ``<NAME>`` is set to a non-blank value.

    Raises:
        ValueError: For a name in :data:`RESERVED_NAMES`.
    """
    _check_name(name)
    if secret_file_path(name, environ):
        return True
    return bool((_environ(environ).get(name) or "").strip())


def get_secret(name: str, environ: Mapping[str, str] | None = None) -> str | None:
    """Return a secret from ``<NAME>_FILE`` if set, otherwise from ``$<NAME>``.

    Args:
        name: The secret's name, e.g. ``ANTHROPIC_API_KEY``.
        environ: Mapping to read, or ``None`` for :data:`os.environ`.

    Returns:
        The stripped value, or ``None`` when neither variable is set.

    Raises:
        SecretFileError: When ``<NAME>_FILE`` is set but cannot supply a value.
        ValueError: For a name in :data:`RESERVED_NAMES`.
    """
    _check_name(name)
    env = _environ(environ)
    path = secret_file_path(name, env)
    if path:
        value = _read_secret_file(name, path)
        if (env.get(name) or "").strip():
            _log_source_once(name, f"file {path} (${name} is also set and is ignored)")
        else:
            _log_source_once(name, f"file {path}")
        return value
    value = (env.get(name) or "").strip()
    if value:
        _log_source_once(name, f"${name}")
        return value
    return None


__all__ = [
    "FILE_SUFFIX",
    "RESERVED_NAMES",
    "SecretFileError",
    "get_secret",
    "reset_logged_sources",
    "secret_configured",
    "secret_file_path",
]
