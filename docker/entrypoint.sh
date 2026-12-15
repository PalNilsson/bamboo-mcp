#!/bin/sh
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
# Bamboo MCP container entrypoint (M-2, M-14).  Runs under tini.
#
# 1. Builds the CA bundle every TLS client in the server uses: the image's
#    system CAs plus the CERN CA certificates from CVMFS, which is mounted on
#    aipanda033 and in Kubernetes alike.  Nothing is downloaded at build time
#    and nothing is committed; a CA that CERN rotates arrives through CVMFS.
#    The bundle is pointed at by SSL_CERT_FILE (httpx: PanDA MCP, the LLM
#    SDKs), REQUESTS_CA_BUNDLE (requests: BigPanDA) and ASKPANDA_OPENSEARCH_CA
#    (opensearch-py), unless the operator has already set them.
# 2. Warns when the UID it runs as has no account entry in the image, because
#    Apptainer (core-dump analysis) cannot start without one (M-17).
# 3. Starts the requested mode:
#
#      server     (default) the MCP server, python -m bamboo.server_http;
#                 host and port from BAMBOO_HTTP_HOST / BAMBOO_HTTP_PORT
#      streamlit  the Streamlit UI (manual testing on aipanda033 only)
#      tui        the Textual UI (manual testing; needs docker run -it)
#      <other>    run that command, e.g. bash, or bamboo-job-agent ...
#
# Settings (all optional):
#   BAMBOO_CA_CVMFS_DIR      default /cvmfs/grid.cern.ch/etc/grid-security/certificates
#   BAMBOO_CA_CVMFS_GLOB     default CERN*.pem
#   BAMBOO_CA_SYSTEM_BUNDLE  default /etc/ssl/certs/ca-certificates.crt
#   BAMBOO_CA_BUNDLE_DIR     default /tmp/bamboo-ca (in the container, not the host)
#   BAMBOO_STREAMLIT_HOST    default 127.0.0.1
#   BAMBOO_STREAMLIT_PORT    default 8501

set -eu

log() {
    printf '[bamboo-entrypoint] %s\n' "$*" >&2
}

build_ca_bundle() {
    if [ -n "${SSL_CERT_FILE:-}" ]; then
        log "SSL_CERT_FILE is set by the operator; using it as is"
        : "${REQUESTS_CA_BUNDLE:=$SSL_CERT_FILE}"
        : "${ASKPANDA_OPENSEARCH_CA:=$SSL_CERT_FILE}"
        export REQUESTS_CA_BUNDLE ASKPANDA_OPENSEARCH_CA
        return 0
    fi
    system_bundle=${BAMBOO_CA_SYSTEM_BUNDLE:-/etc/ssl/certs/ca-certificates.crt}
    cvmfs_dir=${BAMBOO_CA_CVMFS_DIR:-/cvmfs/grid.cern.ch/etc/grid-security/certificates}
    pattern=${BAMBOO_CA_CVMFS_GLOB:-CERN*.pem}
    out_dir=${BAMBOO_CA_BUNDLE_DIR:-/tmp/bamboo-ca}
    out="$out_dir/ca-bundle.pem"

    mkdir -p "$out_dir"
    if [ ! -r "$system_bundle" ]; then
        log "ERROR: system CA bundle $system_bundle is not readable"
        exit 70
    fi
    cp "$system_bundle" "$out.tmp"
    added=0
    skipped=0
    # $pattern is expanded by the shell on purpose: it is a glob.
    for cert in "$cvmfs_dir"/$pattern; do
        [ -f "$cert" ] || continue
        if grep -q -- '-----BEGIN CERTIFICATE-----' "$cert"; then
            printf '\n# %s\n' "$cert" >> "$out.tmp"
            cat "$cert" >> "$out.tmp"
            added=$((added + 1))
        else
            skipped=$((skipped + 1))
        fi
    done
    mv "$out.tmp" "$out"
    if [ "$added" -eq 0 ]; then
        log "WARNING: no CA certificates matching '$pattern' in $cvmfs_dir (is CVMFS mounted?);" \
            "using system CAs only, so TLS to hosts signed by a CERN CA will fail"
    else
        log "CA bundle $out: system CAs + $added CERN CA file(s) from $cvmfs_dir"
    fi
    if [ "$skipped" -gt 0 ]; then
        log "WARNING: skipped $skipped file(s) matching '$pattern' that hold no PEM certificate"
    fi
    SSL_CERT_FILE=$out
    REQUESTS_CA_BUNDLE=${REQUESTS_CA_BUNDLE:-$out}
    ASKPANDA_OPENSEARCH_CA=${ASKPANDA_OPENSEARCH_CA:-$out}
    export SSL_CERT_FILE REQUESTS_CA_BUNDLE ASKPANDA_OPENSEARCH_CA
}

check_account_entry() {
    # Apptainer (core-dump analysis) refuses to start for a UID with no
    # account entry.  Say so now, by name, instead of letting the first
    # analysis fail with "unknown userid" (M-17).
    uid=$(id -u)
    if ! getent passwd "$uid" >/dev/null 2>&1; then
        log "WARNING: no account entry for UID $uid in this image, so core-dump analysis" \
            "(Apptainer) will fail; rebuild with --build-arg RUNTIME_UID=$uid" \
            "RUNTIME_GID=$(id -g), or run as a UID the image knows"
    fi
}

streamlit_app() {
    python -c 'import importlib.util; print(importlib.util.find_spec("interfaces.streamlit.chat").origin)'
}

mode=${1:-server}
if [ "$#" -gt 0 ]; then shift; fi

build_ca_bundle
check_account_entry

case "$mode" in
    server)
        exec python -m bamboo.server_http "$@"
        ;;
    streamlit)
        exec streamlit run "$(streamlit_app)" \
            --server.address "${BAMBOO_STREAMLIT_HOST:-127.0.0.1}" \
            --server.port "${BAMBOO_STREAMLIT_PORT:-8501}" \
            --server.headless true \
            --browser.gatherUsageStats false \
            "$@"
        ;;
    tui)
        exec python -m interfaces.textual.chat "$@"
        ;;
    *)
        exec "$mode" "$@"
        ;;
esac
