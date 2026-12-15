"""Minimal BigPanDA HTTP helpers for standalone (no bamboo core) use.

Used only when ``bamboo.tools._panda_http`` is not importable, i.e. when
the plugin is installed without bamboo core.  Keep this in sync with the
canonical helpers in ``bamboo.tools._panda_http``.
"""
from __future__ import annotations

import logging
import os
import re
from collections import Counter
from typing import Any, Callable
from urllib.parse import urlsplit

import requests

# The credential loader lives in bamboo core.  This module also serves a
# plugin installed without core, which reads the plain environment variable.
_get_secret: Callable[[str], str | None] | None
#: Errors from the loader to catch; empty without core, which catches nothing.
_SECRET_ERRORS: tuple[type[Exception], ...]
try:
    from bamboo.credentials import SecretFileError as _SecretFileError
    from bamboo.credentials import get_secret as _loader_get_secret

    _get_secret = _loader_get_secret
    _SECRET_ERRORS = (_SecretFileError,)
except ImportError:  # pragma: no cover - exercised only without bamboo core
    _get_secret = None
    _SECRET_ERRORS = ()

logger: logging.Logger = logging.getLogger(__name__)


def get_base_url() -> str:
    """Return the BigPanDA base URL from the environment.

    Reads the ``PANDA_BASE_URL`` environment variable, falling back to
    the public BigPanDA instance. Trailing slashes are stripped so
    callers can safely append path segments with ``/``.

    Returns:
        The base URL string, without a trailing slash.
    """
    return os.getenv("PANDA_BASE_URL", "https://bigpanda.cern.ch").rstrip("/")


#: Environment variable holding the BigPanDA access token.
ENV_MONITOR_TOKEN: str = "PANDA_MONITOR_TOKEN"

#: Environment variable overriding the Authorization scheme.  Set it to an
#: empty string to send the token value bare, with no scheme prefix.
ENV_MONITOR_TOKEN_SCHEME: str = "PANDA_MONITOR_TOKEN_SCHEME"

#: Scheme used when :data:`ENV_MONITOR_TOKEN_SCHEME` is unset.  ``Token``
#: rather than ``Bearer``: BigPanDA answers ``Bearer`` with ``401 {"detail":
#: "Invalid ATLAS IAM token: Not enough segments"}``, because under that
#: scheme it expects an ATLAS IAM JWT, while the credential it actually issues
#: for this is an opaque 40-character token presented as ``Token <value>``.
DEFAULT_MONITOR_TOKEN_SCHEME: str = "Token"

#: The only host the token is ever sent to, and only over HTTPS on the
#: default port.  Exact match: not a suffix, so ``bigpanda.cern.ch.example.org``
#: does not qualify, and not derived from ``PANDA_BASE_URL``, so pointing the
#: base URL somewhere else cannot redirect the credential there.
#:
#: Every path on that host gets it.  Until late 2026 the token went only to
#: ``/filebrowser`` and ``/media/``, because job and task metadata were served
#: unauthenticated and answered ``401`` when an ``Authorization`` header was
#: present.  BigPanDA has since put every endpoint behind the token; measured
#: on 2026-12-15 (evidence E1), each of job metadata (``/job?pandaid=…&json``),
#: task metadata (``/task/<id>/?json``), the task's job list
#: (``/jobs/?jeditaskid=…&json``) and the file listing
#: (``/filebrowser/?pandaid=…&json``) answers ``401 {"error": "No token
#: provided"}`` without it and ``200`` with ``Token <value>``.
TOKEN_HOSTS: tuple[str, ...] = ("bigpanda.cern.ch",)


def url_needs_token(url: str) -> bool:
    """Report whether the BigPanDA token may be sent with a request to *url*.

    Both must hold: the scheme is ``https`` and the host is one of
    :data:`TOKEN_HOSTS` on the default port.  Any path on that host qualifies,
    because BigPanDA requires the token on all of them.

    Args:
        url: The URL about to be requested.

    Returns:
        ``True`` for any HTTPS URL on BigPanDA, ``False`` for every other
        scheme, host or port, and for a malformed URL.
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme != "https" or port not in (None, 443):
        return False
    return (parts.hostname or "") in TOKEN_HOSTS


#: Leading text that marks a response body as an HTML document: a doctype,
#: or an ``<html>`` tag (``<html`` followed by ``>`` or whitespace, so a
#: word such as ``<htmlish>`` does not count).
_HTML_START: re.Pattern[str] = re.compile(r"(?:<!doctype\s+html|<html[\s>])", re.IGNORECASE)

#: What to tell the reader when BigPanDA answers with an HTML page.
LOGIN_PAGE_REASON: str = (
    "BigPanDA returned an HTML page instead of data — usually its login page, "
    "meaning the token is missing or not accepted for this endpoint; check "
    "PANDA_MONITOR_TOKEN_FILE / PANDA_MONITOR_TOKEN on the server"
)


def is_html_page(text: str) -> bool:
    """Report whether a response body is an HTML document.

    Decided by the body, not the ``Content-Type``: Django serves plain text
    as ``text/html`` by default, so a log file can carry that type, while no
    log file and no JSON document begins with an HTML doctype or ``<html>``.

    Args:
        text: The response body.

    Returns:
        ``True`` when the body, after leading whitespace and a byte-order
        mark, starts with ``<!DOCTYPE html`` or ``<html`` (any case).
    """
    head = text[:512].lstrip("\ufeff \t\r\n")
    return _HTML_START.match(head) is not None


#: Errors already logged by :func:`monitor_token`, so a broken token file is
#: reported once per distinct problem rather than once per request.
_reported_token_errors: set[str] = set()


def monitor_token() -> str:
    """Return the BigPanDA token, or an empty string when none is usable.

    Read on every call through :func:`bamboo.credentials.get_secret` when
    bamboo core is installed (otherwise from the environment only):
    ``PANDA_MONITOR_TOKEN_FILE`` wins when set, otherwise
    ``PANDA_MONITOR_TOKEN``.  Reading per call means a rotated token file is
    used by the next request, with no restart.

    A token file that is set but unusable sends no token at all, never the
    environment value, and is logged at ERROR once per distinct problem.  The
    request then fails with BigPanDA's 401, whose reason already names the
    token.

    Returns:
        The token, or ``""``.
    """
    if _get_secret is None:
        return os.getenv(ENV_MONITOR_TOKEN, "").strip()
    try:
        return _get_secret(ENV_MONITOR_TOKEN) or ""
    except _SECRET_ERRORS as exc:
        message = str(exc)
        if message not in _reported_token_errors:
            _reported_token_errors.add(message)
            logger.error("BigPanDA token unavailable; sending no token: %s", message)
        return ""


def panda_monitor_headers(url: str) -> dict[str, str]:
    """Return the Authorization header for a BigPanDA URL, if it takes one.

    BigPanDA used to serve its ``&json`` forms unauthenticated.  It no longer
    does: every endpoint, metadata included, answers an unauthenticated
    request with ``401`` and ``{"error": "No token provided"}``, so nothing can
    be read without the credential (see :data:`TOKEN_HOSTS`).

    The token is read on every call rather than captured at import (see
    :func:`monitor_token`), so it can be supplied or rotated without a restart,
    and a test can set one with ``monkeypatch.setenv``.

    The scheme is configurable because BigPanDA accepts more than one and the
    right one is a property of the deployment, not of this code: ``Token`` is
    the default, and setting :data:`ENV_MONITOR_TOKEN_SCHEME` to an empty
    string sends the raw value for a deployment that wants it unprefixed.

    Args:
        url: The URL about to be requested.  Required rather than optional:
            a credential helper whose default is "send it" is the wrong shape,
            and every caller has the URL to hand.

    Returns:
        ``{"Authorization": ...}`` when a token is configured *and* the URL is
        an HTTPS URL on BigPanDA, otherwise an empty dict, so callers can
        always splat the result into their headers.
    """
    if not url_needs_token(url):
        return {}
    token: str = monitor_token()
    if not token:
        return {}
    scheme: str = os.getenv(
        ENV_MONITOR_TOKEN_SCHEME, DEFAULT_MONITOR_TOKEN_SCHEME
    ).strip()
    return {"Authorization": f"{scheme} {token}" if scheme else token}


def fetch_jsonish(
    url: str,
    timeout: int = 30,
) -> tuple[int, str, str, dict[str, Any] | None]:
    """Fetch a URL and return parsed response components.

    Sends a GET request with JSON and AskPanDA user-agent headers.
    Non-2xx responses and non-JSON bodies are returned with
    ``json_or_none`` set to ``None`` so callers can handle them
    uniformly.

    Args:
        url: The URL to fetch.
        timeout: HTTP timeout in seconds.

    Returns:
        A tuple of ``(status_code, content_type, body_text,
        parsed_json_or_none)``. ``parsed_json_or_none`` is ``None``
        when the response is not a 2xx JSON object.
    """
    resp = requests.get(
        url,
        timeout=timeout,
        headers={
            "Accept": "application/json",
            "User-Agent": "AskPanDA/1.0",
            **panda_monitor_headers(url),
        },
        allow_redirects=True,
    )
    status = resp.status_code
    ctype = (resp.headers.get("content-type") or "").lower()
    text = resp.text or ""
    if status < 200 or status >= 300:
        return status, ctype, text, None
    if is_html_page(text):
        # A 2xx HTML page where JSON was asked for is a login page, not data.
        # Callers only see "no JSON", so the cause is named here.
        logger.warning("%s: %s (HTTP %d, %s)", url, LOGIN_PAGE_REASON, status, ctype or "no content type")
        return status, ctype, text, None
    try:
        data = resp.json()
        return status, ctype, text, data if isinstance(data, dict) else {"_data": data}
    except Exception:  # pylint: disable=broad-exception-caught
        return status, ctype, text, None


def job_counts_from_payload(payload: dict[str, Any]) -> dict[str, int]:
    """Count job statuses in a BigPanDA task payload.

    Looks for a job list under the keys ``jobs``, ``jobList``, or
    ``joblist`` and tallies each job's status string. Jobs with a
    missing or non-string status are silently skipped.

    Args:
        payload: Parsed JSON payload returned by the BigPanDA API.

    Returns:
        A mapping of status string to occurrence count, e.g.
        ``{"finished": 42, "failed": 3}``. Empty dict if no job list
        is found.
    """
    jobs: list[Any] | None = next(
        (payload.get(k) for k in ("jobs", "jobList", "joblist")
         if isinstance(payload.get(k), list)),
        None,
    )
    if not jobs:
        return {}
    statuses = [
        j.get("jobStatus") or j.get("status") or j.get("job_status")
        for j in jobs
        if isinstance(j, dict)
    ]
    return dict(Counter(s for s in statuses if isinstance(s, str) and s))


def datasets_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Summarise dataset statuses and file counts in a BigPanDA task payload.

    Aggregates per-dataset file counters and collects the five datasets
    with the most failed files for quick triage.

    Args:
        payload: Parsed JSON payload returned by the BigPanDA API.

    Returns:
        A dict with the following keys:

        - ``dataset_count`` (int): Total number of datasets.
        - ``status_counts`` (dict[str, int]): Tally of dataset statuses.
        - ``nfilesfailed_total`` (int): Sum of failed files across all datasets.
        - ``nfilesfinished_total`` (int): Sum of finished files.
        - ``nfileswaiting_total`` (int): Sum of waiting files.
        - ``nfilesmissing_total`` (int): Sum of missing files.
        - ``worst_datasets`` (list[dict]): Up to five datasets with the
          highest ``nfilesfailed``, sorted descending.

        Returns an empty dict if ``payload`` contains no ``datasets`` list.
    """
    datasets = payload.get("datasets")
    if not isinstance(datasets, list):
        return {}
    sc: Counter[str] = Counter()
    totals: dict[str, int] = {"failed": 0, "finished": 0, "waiting": 0, "missing": 0}
    key_map: dict[str, str] = {
        "nfilesfailed": "failed",
        "nfilesfinished": "finished",
        "nfileswaiting": "waiting",
        "nfilesmissing": "missing",
    }
    worst: list[dict[str, Any]] = []
    for ds in datasets:
        if not isinstance(ds, dict):
            continue
        st = ds.get("status") or ""
        if st:
            sc[st] += 1
        for k, t in key_map.items():
            v = ds.get(k)
            if isinstance(v, int):
                totals[t] += v
        nff = ds.get("nfilesfailed")
        if isinstance(nff, int) and nff > 0:
            worst.append({
                "datasetname": ds.get("datasetname"),
                "status": ds.get("status"),
                "nfilesfailed": nff,
                "nfiles": ds.get("nfiles"),
            })
    worst = sorted(worst, key=lambda x: x.get("nfilesfailed") or 0, reverse=True)[:5]
    return {
        "dataset_count": len(datasets),
        "status_counts": dict(sc),
        "nfilesfailed_total": totals["failed"],
        "nfilesfinished_total": totals["finished"],
        "nfileswaiting_total": totals["waiting"],
        "nfilesmissing_total": totals["missing"],
        "worst_datasets": worst,
    }
