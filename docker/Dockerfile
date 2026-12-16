# syntax=docker/dockerfile:1
#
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
#
# Bamboo MCP: the MCP server, plus the Streamlit and Textual UIs for manual
# testing (decisions M-1 – M-16).  Modelled on the bamboo-mcp-services image.
#
# Build with docker/build.sh, which fixes the platform (linux/amd64, also from
# an Apple Silicon Mac), the version and the commit.  README-container.md has
# the aipanda033 run command and the checks.

ARG PYTHON_IMAGE=python:3.12-slim-bookworm
# Set by docker/build.sh.
ARG VERSION=unknown
ARG GIT_COMMIT=unknown

# ──────────────────────────────────────────────────────────────────────────────
FROM ${PYTHON_IMAGE} AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
WORKDIR /build

# 1. Dependencies, exactly as locked (M-4).  --no-deps, so a package missing
#    from the lock fails 'pip check' below instead of floating to the newest.
COPY requirements/runtime-py312.txt requirements/
RUN pip install --no-deps -r requirements/runtime-py312.txt

# 2. The local packages, each installed from its wheel: core, the ATLAS and
#    ePIC plugins, and the root package (the interfaces).  Not editable, so a
#    file missing from a wheel shows up here and not on the first request.
#    Every directory is written with "./": pip reads a bare "core" as a
#    package name to look up on PyPI, not as the local directory.
COPY pyproject.toml LICENSE ./
COPY core ./core
COPY packages/askpanda_atlas ./packages/askpanda_atlas
COPY packages/askpanda_epic ./packages/askpanda_epic
COPY interfaces ./interfaces
RUN set -eux; \
    for project in ./core ./packages/askpanda_atlas ./packages/askpanda_epic .; do \
        pip wheel --no-deps --wheel-dir /tmp/dist "${project}"; \
    done; \
    pip install --no-deps /tmp/dist/*.whl; \
    pip check

# 3. The shared-format packages must be the versions bamboo-mcp-services runs:
#    it writes the DuckDB and ChromaDB files this server reads.
COPY docker/shared-pins.txt /opt/bamboo/shared-pins.txt
RUN python - /opt/bamboo/shared-pins.txt <<'EOF'
import importlib.metadata as md, re, sys
bad = []
for line in open(sys.argv[1], encoding="utf-8"):
    m = re.match(r"^\s*([A-Za-z0-9._-]+)==(\S+)\s*$", line)
    if m and md.version(m.group(1)) != m.group(2):
        bad.append(f"{m.group(1)}: installed {md.version(m.group(1))}, shared pin {m.group(2)}")
if bad:
    sys.exit("shared pins violated: " + "; ".join(bad))
print("shared pins OK")
EOF

# 4. The query embedding model (M-5).  doc_search embeds the question with
#    ChromaDB's default embedding function, ONNX all-MiniLM-L6-v2, which
#    ChromaDB downloads on first use and checks against the SHA-256 pinned in
#    chromadb itself.  Downloading it here, once, means the server never
#    reaches the network for it.  ChromaDB keeps it under $HOME/.cache/chroma.
ENV HOME=/build/home
RUN set -eux; \
    python -c 'from chromadb.utils.embedding_functions import DefaultEmbeddingFunction as E; v = E()(["probe"]); assert len(v[0]) == 384, len(v[0])'; \
    test -f /build/home/.cache/chroma/onnx_models/all-MiniLM-L6-v2/onnx/model.onnx

# 5. What went into this image, for anyone holding only the image.
ARG GIT_COMMIT
RUN set -eux; \
    lock_sha256="$(sha256sum requirements/runtime-py312.txt | cut -d' ' -f1)"; \
    onnx_sha256="$(sha256sum /build/home/.cache/chroma/onnx_models/all-MiniLM-L6-v2/onnx/model.onnx | cut -d' ' -f1)"; \
    version="$(python -c 'import importlib.metadata as m; print(m.version("bamboo"))')"; \
    printf '{\n  "version": "%s",\n  "git_commit": "%s",\n  "lock_sha256": "%s",\n  "chroma_onnx_model_sha256": "%s"\n}\n' \
        "${version}" "${GIT_COMMIT}" "${lock_sha256}" "${onnx_sha256}" \
        > /opt/bamboo/build-info.json; \
    cat /opt/bamboo/build-info.json

# ──────────────────────────────────────────────────────────────────────────────
FROM ${PYTHON_IMAGE} AS runtime

# tini: PID 1 and subreaper; it also reaps the detached core-dump workers.
# ca-certificates: the system half of the CA bundle (see "CA bundle" below).
RUN set -eux; \
    apt-get update; \
    apt-get install -y --no-install-recommends tini ca-certificates; \
    rm -rf /var/lib/apt/lists/*

# Runs under any UID (M-7, as the services image): the default user is 10001,
# and everything it must write is owned by group 0 with group permissions
# equal to the owner's.  On aipanda033 it runs as atlpan with --group-add 0;
# core-dump analysis additionally needs that UID's account entry (below).
RUN set -eux; \
    useradd --uid 10001 --gid 0 --no-log-init --create-home --home-dir /home/bamboo \
        --shell /usr/sbin/nologin bamboo; \
    mkdir -p /data/bamboo /tmp/bamboo /tmp/bamboo-ca; \
    cp /etc/ssl/certs/ca-certificates.crt /tmp/bamboo-ca/ca-bundle.pem; \
    chown -R 10001:0 /home/bamboo /data/bamboo /tmp/bamboo /tmp/bamboo-ca; \
    chmod -R g=u /home/bamboo /data/bamboo /tmp/bamboo /tmp/bamboo-ca

# An account entry for the UID the container actually runs as (M-17).
# Apptainer, which core-dump analysis starts from CVMFS, looks the user up and
# stops with "Couldn't determine user account information: user: unknown
# userid" when there is no entry (spike E4, 2026-12-15).  The default is atlpan
# on aipanda033; a Kubernetes pod runs as the same UID.  Written at build time
# so that /etc/passwd stays read-only and nothing is preloaded at run time.
# The shell is bash, as in the configuration the spike proved.
ARG RUNTIME_USER=atlpan
ARG RUNTIME_UID=29817
ARG RUNTIME_GROUP=zp
ARG RUNTIME_GID=1307
RUN set -eux; \
    if ! getent group "${RUNTIME_GID}" >/dev/null; then \
        groupadd --gid "${RUNTIME_GID}" "${RUNTIME_GROUP}"; \
    fi; \
    if ! getent passwd "${RUNTIME_UID}" >/dev/null; then \
        useradd --uid "${RUNTIME_UID}" --gid "${RUNTIME_GID}" --groups 0 --no-log-init \
            --no-create-home --home-dir /home/bamboo --shell /bin/bash "${RUNTIME_USER}"; \
    fi; \
    getent passwd "${RUNTIME_UID}"; \
    getent group "${RUNTIME_GID}"

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /opt/bamboo /opt/bamboo
COPY --from=builder --chown=10001:0 /build/home/.cache/chroma /home/bamboo/.cache/chroma
COPY --chmod=0755 docker/entrypoint.sh /opt/bamboo/entrypoint.sh
RUN chmod -R g=u /home/bamboo/.cache

# CA bundle (M-14, C11): one fixed file that every TLS client is pointed at
# here, in the image's own environment, so that every process sees it,
# including 'docker exec'.  It ships with the system CAs only (copied above);
# the entrypoint rewrites it at start-up with the CERN CAs from CVMFS.  Set
# SSL_CERT_FILE to another file in the env file to use your own instead.
ENV BAMBOO_CA_BUNDLE=/tmp/bamboo-ca/ca-bundle.pem \
    SSL_CERT_FILE=/tmp/bamboo-ca/ca-bundle.pem \
    REQUESTS_CA_BUNDLE=/tmp/bamboo-ca/ca-bundle.pem \
    ASKPANDA_OPENSEARCH_CA=/tmp/bamboo-ca/ca-bundle.pem

# Path defaults are the aipanda033 layout (M-7), identical inside and outside
# the container; the env file can override any of them.  Secrets are never
# set here: they come from files under /run/secrets/bamboo (M-9).
ENV PATH=/opt/venv/bin:$PATH \
    HOME=/home/bamboo \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    ANONYMIZED_TELEMETRY=False \
    BAMBOO_HTTP_HOST=127.0.0.1 \
    BAMBOO_HTTP_PORT=8000 \
    PANDA_DUCKDB_PATH=/data/bamboo/db/jobs.duckdb \
    CRIC_DUCKDB_PATH=/data/bamboo/db/cric.db \
    BAMBOO_CHROMA_PATH=/data/bamboo/db/chromadb-v2 \
    BAMBOO_REST_STORE_ROOT=/data/bamboo/state/rest-analysis \
    BAMBOO_COST_STATE_ROOT=/data/bamboo/state/cost \
    BAMBOO_CORE_ANALYSIS_ROOT=/tmp/bamboo/core-analysis \
    ATLAS_LOCAL_ROOT_BASE=/cvmfs/atlas.cern.ch/repo/ATLASLocalRootBase

USER 10001
WORKDIR /home/bamboo

# Build-time smoke test, as the runtime user:
# - the server app imports and the ATLAS plugin's tools are found (/readyz);
# - the embedding model loads with the network unreachable;
# - the commands the runbook uses are on PATH.
RUN set -eux; \
    ASKPANDA_PLUGIN=atlas python -c 'import bamboo.entrypoints.http; from bamboo.readiness import readiness_report as r; ok, body = r(); print(body); assert ok'; \
    HTTPS_PROXY=http://127.0.0.1:9 HTTP_PROXY=http://127.0.0.1:9 NO_PROXY= \
        python -c 'from chromadb.utils.embedding_functions import DefaultEmbeddingFunction as E; assert len(E()(["offline"])[0]) == 384'; \
    for cmd in tini bash streamlit bamboo-job-agent; do command -v "${cmd}"; done

ARG VERSION
ARG GIT_COMMIT
LABEL org.opencontainers.image.title="bamboo-mcp" \
      org.opencontainers.image.description="Bamboo MCP server (AskPanDA), with Streamlit and Textual UIs for testing" \
      org.opencontainers.image.source="https://github.com/PalNilsson/bamboo-mcp" \
      org.opencontainers.image.licenses="Apache-2.0" \
      org.opencontainers.image.version="${VERSION}" \
      org.opencontainers.image.revision="${GIT_COMMIT}"

EXPOSE 8000

# Liveness only (/healthz).  Readiness, /readyz, is for operators and the
# Kubernetes readiness probe.  Loopback reaches the server whether it binds
# 127.0.0.1 (aipanda033) or 0.0.0.0 (a pod).
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('BAMBOO_HTTP_PORT', '8000'), timeout=5)"]

# tini -s also works with --pid=host (S-23), where tini is not PID 1.
ENTRYPOINT ["tini", "-s", "--", "/opt/bamboo/entrypoint.sh"]
CMD ["server"]
