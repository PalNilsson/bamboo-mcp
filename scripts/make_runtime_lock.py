#!/usr/bin/env python3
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

r"""Derive the image's runtime lock from a ``pip freeze`` of aipanda033 (M-4).

Adapted from bamboo-mcp-services' script of the same name (S-21), for a
repository that ships several packages and keeps its optional dependencies in
``requirements-*.txt`` rather than in ``pyproject`` extras:

1. The freeze becomes a constraints file: every ``name==version`` line;
   editable installs drop out.
2. A wheel of each local package in :data:`LOCAL_PROJECTS` is built from a
   temporary copy of the checkout.
3. ``pip install --dry-run --report`` resolves those wheels plus the names in
   ``requirements/image.in`` for Linux x86_64, CPython 3.12, under the
   constraints.  The platform is fixed on the command line, so the result does
   not depend on the machine running this script.
4. Two checks, either of which stops the script without writing:

   - every resolved package must be pinned by the freeze.  A package the
     reference host does not have would otherwise float to whatever PyPI has
     newest, which is exactly what the lock exists to prevent;
   - the shared-format packages in ``docker/shared-pins.txt`` (duckdb,
     chromadb) must resolve to exactly those versions, which
     bamboo-mcp-services also pins.

5. The closure, minus the local packages, is written sorted, one
   ``name==version`` per line.

Usage::

    python scripts/make_runtime_lock.py --freeze bamboo-mcp-freeze.txt \
        --source-label "aipanda033 /data/bamboo/venvs/bamboo-mcp, 2026-12-11"

Step 3 needs access to PyPI.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Iterable, Mapping, Optional, Sequence

REPO = Path(__file__).resolve().parents[1]

#: Default output path, relative to the repository root.
DEFAULT_OUTPUT = REPO / "requirements" / "runtime-py312.txt"

#: Top-level requirements beyond the local packages' own.
DEFAULT_IMAGE_IN = REPO / "requirements" / "image.in"

#: Shared-format pins that must match bamboo-mcp-services.
DEFAULT_SHARED_PINS = REPO / "docker" / "shared-pins.txt"

#: Local packages installed in the image: (directory, distribution name).
#: The order is the install order in the Dockerfile.
LOCAL_PROJECTS: tuple[tuple[str, str], ...] = (
    ("core", "bamboo-core"),
    ("packages/askpanda_atlas", "askpanda-atlas"),
    ("packages/askpanda_epic", "askpanda-epic"),
    (".", "bamboo"),
)

#: Target interpreter for the lock.
PYTHON_VERSION = "3.12"

#: Wheel platform tags accepted for the target.  pip's ``--platform`` does not
#: expand a manylinux tag to the older ones it implies, so every glibc level up
#: to Debian bookworm's 2.36 is listed.
PLATFORM_TAGS = tuple(
    [f"manylinux_2_{minor}_x86_64" for minor in (36, 35, 34, 31, 28, 27, 26, 24, 17, 12, 5)]
    + ["manylinux2014_x86_64", "manylinux1_x86_64", "linux_x86_64"]
)

_PIN = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*==\s*([^\s;#]+)\s*$")
_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:#.*)?$")


class LockError(RuntimeError):
    """The lock cannot be produced; the message says why."""


def normalise(name: str) -> str:
    """Return the PEP 503 normalised form of a distribution name.

    Args:
        name: A distribution name as spelled anywhere (``PyYAML``,
            ``typing_extensions``).

    Returns:
        Lower case, with runs of ``-``, ``_`` and ``.`` replaced by ``-``.
    """
    return re.sub(r"[-_.]+", "-", name).lower()


def local_names() -> frozenset[str]:
    """Return the normalised names of the local packages.

    Returns:
        The set of names from :data:`LOCAL_PROJECTS`.
    """
    return frozenset(normalise(name) for _path, name in LOCAL_PROJECTS)


def parse_pins(lines: Iterable[str]) -> dict[str, str]:
    """Parse ``name==version`` lines, ignoring everything else.

    Args:
        lines: Lines of ``pip freeze`` output or a pins file.

    Returns:
        Normalised name to version.  Editable installs, comments and
        anything not pinned with ``==`` are dropped.
    """
    pins: dict[str, str] = {}
    for line in lines:
        match = _PIN.match(line)
        if match is not None:
            pins[normalise(match.group(1))] = match.group(2)
    return pins


def parse_names(lines: Iterable[str]) -> list[str]:
    """Parse a names-only requirements file such as ``image.in``.

    Args:
        lines: The file's lines.

    Returns:
        The names, in file order.

    Raises:
        LockError: For a line that is neither blank, a comment nor a bare
            name.  Versions belong in the freeze, not here.
    """
    names: list[str] = []
    for number, line in enumerate(lines, start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _NAME.match(stripped)
        if match is None:
            raise LockError(
                f"image.in line {number}: {stripped!r} is not a bare package name "
                f"(versions come from the freeze)"
            )
        names.append(match.group(1))
    return names


def constraints_from_freeze(lines: Iterable[str]) -> list[str]:
    """Turn ``pip freeze`` output into constraint lines.

    Args:
        lines: Lines of ``pip freeze`` output.

    Returns:
        ``name==version`` lines for every pinned package except the local
        ones, which are built from the checkout instead.
    """
    local = local_names()
    return [f"{name}=={version}" for name, version in parse_pins(lines).items() if name not in local]


def closure_from_report(report: Mapping) -> dict[str, str]:
    """Extract the resolved distributions from a ``pip --report`` document.

    Args:
        report: Parsed JSON of ``pip install --dry-run --report``.

    Returns:
        Normalised name to version, for every distribution pip would install
        except the local packages.
    """
    local = local_names()
    closure: dict[str, str] = {}
    for item in report.get("install", []):
        meta = item["metadata"]
        name = normalise(meta["name"])
        if name not in local:
            closure[name] = meta["version"]
    return closure


def check_closure(
    closure: Mapping[str, str],
    freeze: Mapping[str, str],
    shared: Mapping[str, str],
) -> None:
    """Refuse a closure that the reference host or the services would not match.

    Args:
        closure: Resolved normalised name to version.
        freeze: The reference host's pins, normalised.
        shared: Shared-format pins, normalised.

    Raises:
        LockError: Listing every package that is not pinned by the freeze,
            pinned differently, or a shared pin that is missing or different.
    """
    problems: list[str] = []
    for name in sorted(closure):
        if name not in freeze:
            problems.append(f"{name}=={closure[name]} is not installed on the reference host")
        elif freeze[name] != closure[name]:
            problems.append(f"{name} resolved to {closure[name]}, the reference host has {freeze[name]}")
    for name in sorted(shared):
        if name not in closure:
            problems.append(f"shared pin {name}=={shared[name]} is not in the closure")
        elif closure[name] != shared[name]:
            problems.append(
                f"shared pin {name}=={shared[name]} differs from the resolved {closure[name]}; "
                f"bamboo-mcp-services must use the same version"
            )
    if problems:
        raise LockError("lock refused:\n  " + "\n  ".join(problems))


def render_lock(closure: Mapping[str, str], source_label: str) -> str:
    """Render the lock file text.

    The output depends only on its arguments, so regenerating from the same
    freeze reproduces the file byte for byte.

    Args:
        closure: Normalised name to version.
        source_label: Where the freeze came from, recorded in the header.

    Returns:
        The full file text, ending in a newline.
    """
    header = [
        "# Runtime lock for the Bamboo MCP image: Linux x86_64, CPython 3.12.",
        "# GENERATED by scripts/make_runtime_lock.py: do not edit by hand.",
        f"# Source environment: {source_label}",
        "#",
        "# Every package the image's local packages and requirements/image.in need",
        "# at run time, at the version running on the reference host, and nothing",
        "# else.  Install with 'pip install --no-deps -r' and finish with",
        "# 'pip check', so that a missing entry fails the build instead of",
        "# floating to a new version.",
        "#",
        "# duckdb and chromadb MUST equal bamboo-mcp-services' pins",
        "# (docker/shared-pins.txt): the services write the files Bamboo MCP reads.",
        "",
    ]
    body = [f"{name}=={closure[name]}" for name in sorted(closure)]
    return "\n".join(header + body) + "\n"


def build_wheels(dest: Path) -> list[Path]:
    """Build a wheel of each local package from a temporary copy of the checkout.

    Building in the checkout itself would leave ``build/`` and ``.egg-info``
    directories behind, which can shadow an editable install's entry points.

    Args:
        dest: Scratch directory.

    Returns:
        Paths of the built wheels, in :data:`LOCAL_PROJECTS` order.

    Raises:
        LockError: If a build fails.
    """
    copy = dest / "checkout"
    shutil.copytree(
        REPO, copy,
        ignore=shutil.ignore_patterns(
            ".git", "__pycache__", "*.pyc", "*.egg-info", "build", "dist", ".venv", "venv",
            "tests", "docs", ".idea",
        ),
    )
    out = dest / "dist"
    wheels: list[Path] = []
    for rel, name in LOCAL_PROJECTS:
        result = subprocess.run(
            [sys.executable, "-c",
             f"from setuptools import build_meta; print(build_meta.build_wheel({str(out)!r}))"],
            cwd=copy / rel, capture_output=True, text=True, check=False,
        )
        if result.returncode != 0:
            raise LockError(f"wheel build failed for {name}:\n{result.stdout}\n{result.stderr}")
        wheels.append(out / result.stdout.strip().splitlines()[-1])
    return wheels


def resolve(wheels: Sequence[Path], names: Sequence[str], constraints: Path, report: Path) -> dict:
    """Resolve the closure of *wheels* plus *names* for the target platform.

    Args:
        wheels: The local packages' wheels.
        names: Extra top-level requirement names.
        constraints: Constraints file derived from the freeze.
        report: Where pip writes its JSON report.

    Returns:
        The parsed report.

    Raises:
        LockError: If pip cannot resolve the closure under the constraints.
    """
    cmd = [
        sys.executable, "-m", "pip", "install", "--quiet", "--dry-run",
        "--ignore-installed", "--only-binary=:all:",
        "--python-version", PYTHON_VERSION, "--implementation", "cp",
        "--target", str(report.parent / "unused-target"),
        "--report", str(report), "-c", str(constraints),
    ]
    for tag in PLATFORM_TAGS:
        cmd += ["--platform", tag]
    cmd += [str(w) for w in wheels] + list(names)
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise LockError(f"pip could not resolve the closure:\n{result.stdout}\n{result.stderr}")
    return json.loads(report.read_text(encoding="utf-8"))


def build_parser() -> argparse.ArgumentParser:
    """Build the command-line parser.

    Returns:
        The configured parser.
    """
    p = argparse.ArgumentParser(
        description="Derive the image's runtime lock from a pip freeze of the reference host (M-4).",
    )
    p.add_argument("--freeze", required=True, type=Path,
                   help="pip freeze output from the reference environment")
    p.add_argument("--source-label", required=True,
                   help="where the freeze came from, recorded in the file header")
    p.add_argument("--image-in", type=Path, default=DEFAULT_IMAGE_IN,
                   help="top-level requirement names (default: %(default)s)")
    p.add_argument("--shared-pins", type=Path, default=DEFAULT_SHARED_PINS,
                   help="shared-format pins (default: %(default)s)")
    p.add_argument("--output", type=Path, default=DEFAULT_OUTPUT,
                   help="lock file to write (default: %(default)s)")
    return p


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Generate the lock file.

    Args:
        argv: Command-line arguments; ``None`` means ``sys.argv[1:]``.

    Returns:
        Exit code: 0 on success, 1 on failure.
    """
    args = build_parser().parse_args(argv)
    freeze_lines = args.freeze.read_text(encoding="utf-8").splitlines()
    freeze = parse_pins(freeze_lines)
    shared = parse_pins(args.shared_pins.read_text(encoding="utf-8").splitlines())
    try:
        names = parse_names(args.image_in.read_text(encoding="utf-8").splitlines())
        with tempfile.TemporaryDirectory(prefix="bamboo-lock-") as tmp:
            work = Path(tmp)
            constraints_file = work / "constraints.txt"
            constraints_file.write_text("\n".join(constraints_from_freeze(freeze_lines)) + "\n", encoding="utf-8")
            wheels = build_wheels(work)
            report = resolve(wheels, names, constraints_file, work / "report.json")
        closure = closure_from_report(report)
        check_closure(closure, freeze, shared)
    except LockError as exc:
        print(exc, file=sys.stderr)
        return 1
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render_lock(closure, args.source_label), encoding="utf-8")
    print(f"wrote {len(closure)} pins to {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
