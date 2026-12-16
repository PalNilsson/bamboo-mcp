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

"""Tests for the container's entrypoint and build files (M-1 – M-14).

The entrypoint is run for real, with ``sh`` (dash on Debian, as in the image),
against fake CA directories.  The Dockerfile and ``.dockerignore`` are checked
as text for the properties the decisions depend on; building the image is the
operator's step (README-container.md).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
ENTRYPOINT = REPO / "docker" / "entrypoint.sh"
DOCKERFILE = REPO / "docker" / "Dockerfile"
DOCKERIGNORE = REPO / ".dockerignore"

PEM = "-----BEGIN CERTIFICATE-----\nMIIB{name}\n-----END CERTIFICATE-----\n"

pytestmark = pytest.mark.skipif(shutil.which("sh") is None, reason="needs a POSIX sh")


def _run(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Run the entrypoint with a controlled environment.

    Args:
        args: Arguments after the script.
        env: The whole environment (PATH is added).

    Returns:
        The completed process.
    """
    full = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin", **env}
    return subprocess.run(["sh", str(ENTRYPOINT), *args], env=full,
                          capture_output=True, text=True, timeout=120, check=False)


@pytest.fixture()
def ca(tmp_path: Path) -> dict[str, str]:
    """A system bundle, a fake CVMFS CA directory and an output directory.

    Args:
        tmp_path: pytest fixture.

    Returns:
        The environment pointing the entrypoint at them.
    """
    system = tmp_path / "system.crt"
    system.write_text(PEM.format(name="SYSTEM"), encoding="utf-8")
    cvmfs = tmp_path / "certificates"
    cvmfs.mkdir()
    (cvmfs / "CERN-Root-2.pem").write_text(PEM.format(name="CERNROOT"), encoding="utf-8")
    (cvmfs / "CERN-GridCA.pem").write_text(PEM.format(name="CERNGRID"), encoding="utf-8")
    (cvmfs / "OtherCA.pem").write_text(PEM.format(name="OTHER"), encoding="utf-8")
    (cvmfs / "CERN-GridCA.signing_policy").write_text("policy", encoding="utf-8")
    return {
        "BAMBOO_CA_SYSTEM_BUNDLE": str(system),
        "BAMBOO_CA_CVMFS_DIR": str(cvmfs),
        "BAMBOO_CA_BUNDLE": str(tmp_path / "out" / "ca-bundle.pem"),
    }


def _env_of(result: subprocess.CompletedProcess[str]) -> dict[str, str]:
    """Parse ``env`` output.

    Args:
        result: A run whose command was ``env``.

    Returns:
        The environment the exec'd command saw.
    """
    assert result.returncode == 0, result.stderr
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


def test_bundle_is_system_plus_cern_cas(ca: dict[str, str]) -> None:
    """System CAs first, then only the CERN*.pem files, exported to the child."""
    seen = _env_of(_run(["env"], ca))
    bundle = Path(ca["BAMBOO_CA_BUNDLE"])
    assert seen["SSL_CERT_FILE"] == seen["REQUESTS_CA_BUNDLE"] == seen["ASKPANDA_OPENSEARCH_CA"] == str(bundle)
    text = bundle.read_text(encoding="utf-8")
    assert text.index("SYSTEM") < text.index("CERNGRID") and "CERNROOT" in text
    assert "OTHER" not in text and "policy" not in text
    assert not (bundle.parent / "ca-bundle.pem.tmp").exists()


def test_logs_what_it_added(ca: dict[str, str]) -> None:
    """The log line names the count and the directory."""
    result = _run(["true"], ca)
    assert f"+ 2 CERN CA file(s) from {ca['BAMBOO_CA_CVMFS_DIR']}" in result.stderr


def test_missing_cvmfs_warns_and_keeps_system_cas(ca: dict[str, str], tmp_path: Path) -> None:
    """Without CVMFS the server still starts, with a warning naming the cause."""
    ca["BAMBOO_CA_CVMFS_DIR"] = str(tmp_path / "no-cvmfs")
    result = _run(["env"], ca)
    assert "WARNING: no CA certificates" in result.stderr and "CVMFS" in result.stderr
    bundle = Path(_env_of(result)["SSL_CERT_FILE"]).read_text(encoding="utf-8")
    assert "SYSTEM" in bundle and "CERN" not in bundle


def test_non_pem_match_is_skipped_with_warning(ca: dict[str, str]) -> None:
    """A matching file that is not a PEM certificate is not appended."""
    Path(ca["BAMBOO_CA_CVMFS_DIR"], "CERN-broken.pem").write_text("garbage", encoding="utf-8")
    result = _run(["env"], ca)
    assert "skipped 1 file(s)" in result.stderr
    assert "garbage" not in Path(_env_of(result)["SSL_CERT_FILE"]).read_text(encoding="utf-8")


def test_unreadable_system_bundle_stops(ca: dict[str, str], tmp_path: Path) -> None:
    """No system bundle is a hard error, not a silent empty trust store."""
    ca["BAMBOO_CA_SYSTEM_BUNDLE"] = str(tmp_path / "missing.crt")
    result = _run(["true"], ca)
    assert result.returncode == 70 and "not readable" in result.stderr


def test_operator_ssl_cert_file_wins(ca: dict[str, str]) -> None:
    """A preset SSL_CERT_FILE is used as is and becomes the other defaults."""
    seen = _env_of(_run(["env"], {**ca, "SSL_CERT_FILE": "/etc/custom.pem"}))
    assert seen["SSL_CERT_FILE"] == seen["REQUESTS_CA_BUNDLE"] == seen["ASKPANDA_OPENSEARCH_CA"] == "/etc/custom.pem"
    assert not Path(ca["BAMBOO_CA_BUNDLE"]).exists()


def test_image_defaults_naming_the_managed_bundle_still_build_it(ca: dict[str, str]) -> None:
    """The image sets all three variables to the managed file: it is rebuilt.

    This is the normal case in the image (C11): SSL_CERT_FILE equal to
    BAMBOO_CA_BUNDLE is not an operator override.
    """
    managed = ca["BAMBOO_CA_BUNDLE"]
    Path(managed).parent.mkdir(parents=True)
    Path(managed).write_text(PEM.format(name="SYSTEM"), encoding="utf-8")   # as shipped
    env = {**ca, "SSL_CERT_FILE": managed, "REQUESTS_CA_BUNDLE": managed, "ASKPANDA_OPENSEARCH_CA": managed}
    seen = _env_of(_run(["env"], env))
    assert seen["SSL_CERT_FILE"] == seen["REQUESTS_CA_BUNDLE"] == seen["ASKPANDA_OPENSEARCH_CA"] == managed
    text = Path(managed).read_text(encoding="utf-8")
    assert "CERNROOT" in text and "CERNGRID" in text


def test_operator_file_replaces_the_image_defaults(ca: dict[str, str]) -> None:
    """Another SSL_CERT_FILE also replaces the other two where they are the image's."""
    managed = ca["BAMBOO_CA_BUNDLE"]
    env = {**ca, "SSL_CERT_FILE": "/etc/custom.pem", "REQUESTS_CA_BUNDLE": managed,
           "ASKPANDA_OPENSEARCH_CA": managed}
    seen = _env_of(_run(["env"], env))
    assert seen["SSL_CERT_FILE"] == seen["REQUESTS_CA_BUNDLE"] == seen["ASKPANDA_OPENSEARCH_CA"] == "/etc/custom.pem"
    assert not Path(managed).exists()


def test_unwritable_bundle_location_stops(ca: dict[str, str], tmp_path: Path) -> None:
    """A bundle that cannot be written is a hard error, not a silent system-only trust store."""
    blocker = tmp_path / "a-file"
    blocker.write_text("x", encoding="utf-8")
    ca["BAMBOO_CA_BUNDLE"] = str(blocker / "ca-bundle.pem")          # its parent is a file
    result = _run(["true"], ca)
    assert result.returncode == 70 and "cannot write the CA bundle" in result.stderr


def test_operator_opensearch_ca_kept(ca: dict[str, str]) -> None:
    """A preset ASKPANDA_OPENSEARCH_CA is not overwritten."""
    seen = _env_of(_run(["env"], {**ca, "ASKPANDA_OPENSEARCH_CA": "/os.pem"}))
    assert seen["ASKPANDA_OPENSEARCH_CA"] == "/os.pem"
    assert seen["SSL_CERT_FILE"].endswith("ca-bundle.pem")


def _fake_id(tmp_path: Path, uid: int, gid: int) -> str:
    """Create an ``id`` that reports *uid* and *gid*, and return its directory.

    Args:
        tmp_path: pytest fixture.
        uid: What ``id -u`` prints.
        gid: What ``id -g`` prints.

    Returns:
        The directory to put first on PATH.
    """
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    script = bin_dir / "id"
    script.write_text(f'#!/bin/sh\ncase "$1" in -u) echo {uid};; -g) echo {gid};; esac\n', encoding="utf-8")
    script.chmod(0o755)
    return str(bin_dir)


def test_warns_when_uid_has_no_account_entry(ca: dict[str, str], tmp_path: Path) -> None:
    """A UID unknown to the image gets a warning naming the rebuild argument."""
    fake = _fake_id(tmp_path, 4242424, 4343434)
    env = {**ca, "PATH": f"{fake}:{Path(sys.executable).parent}:/usr/bin:/bin"}
    result = subprocess.run(["sh", str(ENTRYPOINT), "true"], env=env,
                            capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert "no account entry for UID 4242424" in result.stderr
    assert "RUNTIME_UID=4242424 RUNTIME_GID=4343434" in result.stderr


def test_no_warning_for_a_known_uid(ca: dict[str, str]) -> None:
    """The UID the tests run as has an entry, so nothing is said."""
    assert "no account entry" not in _run(["true"], ca).stderr


def test_default_mode_is_the_server(ca: dict[str, str]) -> None:
    """``server`` (and no argument) runs bamboo.server_http with the arguments."""
    result = _run(["server", "--help"], ca)
    assert result.returncode == 0, result.stderr
    assert "Streamable HTTP" in result.stdout


def test_other_commands_pass_through_with_arguments(ca: dict[str, str]) -> None:
    """Any other first argument is executed with the rest."""
    result = _run(["sh", "-c", "echo $0 $1", "a", "b"], ca)
    assert result.stdout.strip() == "a b"


def test_streamlit_app_path_resolves() -> None:
    """The streamlit mode can find the installed app module."""
    out = subprocess.run(
        [sys.executable, "-c",
         'import importlib.util; print(importlib.util.find_spec("interfaces.streamlit.chat").origin)'],
        capture_output=True, text=True, check=True,
    ).stdout.strip()
    assert out.endswith(os.path.join("interfaces", "streamlit", "chat.py"))


# ---------------------------------------------------------------------------
# Dockerfile and .dockerignore, as text
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def dockerfile() -> str:
    """Return the Dockerfile text.

    Returns:
        The file content.
    """
    return DOCKERFILE.read_text(encoding="utf-8")


@pytest.mark.parametrize("fragment", [
    "ARG PYTHON_IMAGE=python:3.12-slim-bookworm",
    "pip install --no-deps -r requirements/runtime-py312.txt",
    "COPY docker/shared-pins.txt",
    "shared pins violated",
    "DefaultEmbeddingFunction",
    "HTTPS_PROXY=http://127.0.0.1:9",
    'ENTRYPOINT ["tini", "-s", "--", "/opt/bamboo/entrypoint.sh"]',
    'CMD ["server"]',
    "USER 10001",
    "--uid 10001 --gid 0",
    "chmod -R g=u",
    "/healthz",
    "BAMBOO_HTTP_HOST=127.0.0.1",
    "BAMBOO_COST_STATE_ROOT=/data/bamboo/state/cost",
    "BAMBOO_CORE_ANALYSIS_ROOT=/tmp/bamboo/core-analysis",
    "ARG RUNTIME_UID=29817",
    "cp /etc/ssl/certs/ca-certificates.crt /tmp/bamboo-ca/ca-bundle.pem",
    "ENV BAMBOO_CA_BUNDLE=/tmp/bamboo-ca/ca-bundle.pem",
    "    SSL_CERT_FILE=/tmp/bamboo-ca/ca-bundle.pem",
    "    REQUESTS_CA_BUNDLE=/tmp/bamboo-ca/ca-bundle.pem",
    "    ASKPANDA_OPENSEARCH_CA=/tmp/bamboo-ca/ca-bundle.pem",
    "ARG RUNTIME_GID=1307",
    '--uid "${RUNTIME_UID}" --gid "${RUNTIME_GID}"',
    '    getent passwd "${RUNTIME_UID}"; \\',
])
def test_dockerfile_has(dockerfile: str, fragment: str) -> None:
    """The properties the decisions rely on are present."""
    assert fragment in dockerfile


def test_local_projects_are_paths_not_names(dockerfile: str) -> None:
    """Each local project is given to ``pip wheel`` as a path.

    pip reads a bare ``core`` as a package name to look up on PyPI; only
    ``./core`` (or ``.``) is the local directory.  The first build on
    aipanda033 failed on exactly that.
    """
    line = next(ln for ln in dockerfile.splitlines() if ln.strip().startswith("for project in "))
    projects = line.split(" in ", 1)[1].split(";", 1)[0].split()
    assert projects == ["./core", "./packages/askpanda_atlas", "./packages/askpanda_epic", "."]


def test_pip_check_is_a_command(dockerfile: str) -> None:
    """``pip check`` runs as a command, not only in a comment."""
    commands = [ln.strip() for ln in dockerfile.splitlines() if not ln.lstrip().startswith("#")]
    assert "pip check" in commands


@pytest.mark.parametrize("fragment", [
    "cafiles.cern.ch", "curl ", "pip install -e", "--editable",
    "API_KEY=", "PANDA_MONITOR_TOKEN=", "INSTALL_GEMINI", "askpanda_verarubin", "askcgsim",
])
def test_dockerfile_lacks(dockerfile: str, fragment: str) -> None:
    """No CA downloads, editable installs, baked secrets or dropped plugins."""
    assert fragment not in dockerfile


def test_dockerignore_is_an_allow_list() -> None:
    """Everything is excluded first; only build inputs are let back in."""
    lines = [ln.strip() for ln in DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
             if ln.strip() and not ln.startswith("#")]
    assert lines[0] == "*"
    allowed = {ln[1:] for ln in lines if ln.startswith("!")}
    assert "requirements/runtime-py312.txt" in allowed and "docker/entrypoint.sh" in allowed
    assert not any(a.startswith(("tests", "docs", "scripts", "packages/askcgsim", "packages/askpanda_verarubin"))
                   for a in allowed)
    assert "**/tests" in lines
