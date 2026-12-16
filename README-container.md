# Container image

The Bamboo MCP server as a container image, in the same two stages as the
bamboo-mcp-services image:

- **Stage A:** the image on aipanda033, next to the services container, with
  bind mounts. How to run and update it is in
  [RUNBOOK-container.md](./RUNBOOK-container.md).
- **Stage B:** one Kubernetes pod with two containers, this one and the
  services. Notes at the end; nothing is built yet.

Decisions M-1 – M-16 (2026-12-11) are the reasons behind what follows.

---

## What is in the image

| | |
|---|---|
| Base | `python:3.12-slim-bookworm`, venv `/opt/venv`, `tini -s` as PID 1 |
| Packages | `bamboo-core`, `askpanda_atlas`, `askpanda_epic`, and the root package (the interfaces), installed from wheels |
| Dependencies | exactly `requirements/runtime-py312.txt` (`--no-deps`, then `pip check`) |
| Shared with the services | duckdb 1.5.3 and chromadb 1.5.9 (`docker/shared-pins.txt`); the build fails on any other version |
| Embedding model | ChromaDB's ONNX all-MiniLM-L6-v2 in `$HOME/.cache/chroma`, downloaded at build time; never at run time |
| Default command | the MCP server, `python -m bamboo.server_http` (Streamable HTTP, `/mcp`, port 8000, one worker) |
| Other commands | `streamlit` and `tui` for manual testing on aipanda033; any other command runs as given |
| User | any UID in group 0; default 10001; on aipanda033 `29817:1307` with `--group-add 0` |
| Account entry | atlpan (`29817`, group `zp` `1307`) is in the image's `/etc/passwd`, because Apptainer needs one; build arguments `RUNTIME_UID`, `RUNTIME_GID`, `RUNTIME_USER`, `RUNTIME_GROUP` change it |
| Probes | `GET /healthz` (liveness, the image's `HEALTHCHECK`), `GET /readyz` (readiness) |
| Build record | `/opt/bamboo/build-info.json`: version, commit, lock and model hashes |

Not in the image: the CGSim and Vera Rubin plugins, the Gemini and Mistral
providers, OpenTelemetry export, torch, and every development tool.
`requirements/image.in` lists what is included and says why the rest is not.

### Why this embedding model

`doc_search` embeds the question with ChromaDB's *default* embedding function,
the ONNX export of all-MiniLM-L6-v2. The services' document-monitor embeds the
documents with the sentence-transformers (torch) version of the same model,
pinned in their image. These are two implementations of one model, which is
also how it works on aipanda033 today. Baking the ONNX files in means the
server never downloads them, and needs no torch.

### Paths

The same inside and outside the container (M-7). The image sets these
defaults; the env file can override any of them.

| Variable | Default | Written by |
|---|---|---|
| `PANDA_DUCKDB_PATH` | `/data/bamboo/db/jobs.duckdb` | services' ingestion |
| `CRIC_DUCKDB_PATH` | `/data/bamboo/db/cric.db` | services' cric |
| `BAMBOO_CHROMA_PATH` | `/data/bamboo/db/chromadb-v2` | services' document-monitor |
| `BAMBOO_REST_STORE_ROOT` | `/data/bamboo/state/rest-analysis` | this server |
| `BAMBOO_COST_STATE_ROOT` | `/data/bamboo/state/cost` | this server (the daily cost counter; outside `/tmp` so a restart does not reset the budget) |
| `BAMBOO_CORE_ANALYSIS_ROOT` | `/tmp/bamboo/core-analysis` | this server; core-reaper reads it |
| `ATLAS_LOCAL_ROOT_BASE` | `/cvmfs/atlas.cern.ch/repo/ATLASLocalRootBase` | (CVMFS) |
| `BAMBOO_HTTP_HOST` | `127.0.0.1` | (a pod sets `0.0.0.0`) |

### Secrets

Every secret is read from a file when `<NAME>_FILE` is set, otherwise from
`$<NAME>` (`bamboo.credentials`). When `<NAME>_FILE` is set, the file is the
only source: a missing or empty file is an error, never a fallback to the
variable. The value is never logged; which source was used is logged once.

On aipanda033 the files live in `/etc/bamboo/secrets` (root-owned directory,
files `0400` owned by atlpan) and are mounted read-only at
`/run/secrets/bamboo`. In Kubernetes a Secret will be mounted at the same path,
so the env file does not change between the stages.

| Variable (set in the env file) | File | Used for |
|---|---|---|
| `PANDA_MONITOR_TOKEN_FILE` | `bigpanda-token` | BigPanDA log files and listings (the `askpanda` token, shared with ingestion) |
| `ANTHROPIC_API_KEY_FILE` | `anthropic-api-key` | provider `anthropic` |
| `OPENAI_COMPAT_API_KEY_FILE` | `openai-compat-api-key` | provider `openai_compat` (CERN gateway) |
| `ASKPANDA_OPENSEARCH_FILE` | `opensearch-read-password` | OpenSearch tools |
| `BAMBOO_OPENSEARCH_PROMPTLOG_FILE` | `opensearch-promptlog-password` | prompt logging (on when set) |
| `BAMBOO_SUPERUSER_PASSWORD_FILE` | `superuser-password` | UIs' superuser mode (optional) |
| `BAMBOO_MCP_TOKENS_FILE` | `mcp-client-tokens` | the server's own client tokens (`client_id: token` lines); already a file |

Only the variables for features in use need setting. The BigPanDA token is sent
only over HTTPS to exactly `bigpanda.cern.ch`, where every endpoint now
requires it.

### Certificates

One CA bundle, `/tmp/bamboo-ca/ca-bundle.pem`, serves every TLS client. The
image's own environment points `SSL_CERT_FILE` (httpx: PanDA MCP, the LLM
SDKs), `REQUESTS_CA_BUNDLE` (requests: BigPanDA) and `ASKPANDA_OPENSEARCH_CA`
at it, so every process sees it, `docker exec` included. The image ships it
with the system CAs only; at start-up the entrypoint rewrites it with the
system CAs plus the `CERN*.pem` files from
`/cvmfs/grid.cern.ch/etc/grid-security/certificates`. CVMFS is mounted on
aipanda033 and in Kubernetes, so the CERN CAs are always current and nothing
is committed or downloaded at build time.

- Without CVMFS the server still starts, with a warning, and TLS to hosts with
  a CERN-signed certificate (OpenSearch, PanDA MCP) then fails.
- Setting `SSL_CERT_FILE` to another file uses that file instead.
- If the bundle cannot be written (no group 0), the container stops at once
  with code 70 rather than run with the system CAs only.
- When `ASKPANDA_OPENSEARCH_CA` names a file that does not exist, the OpenSearch
  client logs a warning saying so, then fails TLS against CERN's certificate.

---

## Build

On aipanda033 as root, or on a Mac (both produce linux/amd64):

```bash
IMAGE=registry.cern.ch/askpanda/bamboo-mcp docker/build.sh --network host   # aipanda033 needs --network host
```

- The tag is `<version>-<12-char commit>`. `build.sh` refuses a tree with
  uncommitted changes to tracked files; untracked files don't matter.
- The build needs PyPI and `chroma-onnx-models.s3.amazonaws.com` (the
  embedding model, once).
- The build fails if duckdb or chromadb differ from `docker/shared-pins.txt`,
  if `pip check` fails, or if the model cannot be loaded with the network
  unreachable.

### Refreshing the lock

After a dependency changes on aipanda033, or after editing
`requirements/image.in`:

```bash
# as atlpan, in the venv the server runs in today
pip freeze > /tmp/bamboo-mcp-freeze.txt
# anywhere with PyPI access, in the checkout
python scripts/make_runtime_lock.py --freeze /tmp/bamboo-mcp-freeze.txt \
    --source-label "aipanda033 /data/bamboo/venvs/bamboo-mcp, $(date +%F)"
git diff requirements/runtime-py312.txt
```

The script refuses to write a lock that contains a package not installed on
aipanda033, or one at a different version, or a duckdb/chromadb that differs
from the shared pins. A change to the shared pins must be made in
bamboo-mcp-services at the same time.

---

## Stage B: Kubernetes notes

Nothing is built yet. Constraints for whoever writes the manifests (M-16):

- **Pod:** one pod with the services container, `shareProcessNamespace: true`
  (core-reaper checks this server's worker PIDs), and
  `terminationGracePeriodSeconds` of 45 or more.
- **Command:** the default (`server`). The Streamlit and Textual modes are not
  used in Kubernetes; the UI is BigPanDA's.
- **Configuration:** a ConfigMap with the env file's keys, via `envFrom`, plus
  `BAMBOO_HTTP_HOST=0.0.0.0`.
- **Secrets:** one Secret whose keys are the file names in the table above,
  mounted as a **directory** at `/run/secrets/bamboo`, never with `subPath`
  (a `subPath` mount does not see rotated values).
- **Volumes:** the shared `ReadWriteOnce` PVC at `/data/bamboo` (local block
  storage, as the services' notes say); an `emptyDir` at `/tmp/bamboo` with
  `sizeLimit` above `BAMBOO_CORE_ANALYSIS_QUOTA_BYTES` (default 50 GiB, which
  may be worth lowering); CVMFS through the CSI driver at `/cvmfs`. With
  `readOnlyRootFilesystem`, also an `emptyDir` at `/tmp/bamboo-ca`, which the
  entrypoint writes the CA bundle into.
- **Probes:** liveness `httpGet /healthz :8000`; readiness `httpGet /readyz
  :8000`. Neither needs a token.
- **User:** `runAsUser: 29817`, `runAsGroup: 1307` (the UID the image has an
  account entry for; another UID needs a rebuild with `RUNTIME_UID`), with
  group 0 added (`supplementalGroups: [0]`) or an `fsGroup` matching the
  services.
- **Egress:** `bigpanda.cern.ch`, `os-atlas.cern.ch`, `aipanda120.cern.ch:8443`
  (PanDA MCP), the LLM endpoint (`api.anthropic.com` and/or `aigw.cern.ch`),
  `raw.githubusercontent.com` and `github.com` (code and pilot-source tools).
- **Core-dump analysis** needs Apptainer from CVMFS inside the container. The
  aipanda033 spike (E4, 2026-12-15) showed it needs two things: an account
  entry for the UID (in the image, M-17) and a seccomp profile that allows a
  user namespace. Docker's default profile does not; `seccomp=unconfined`
  does, and `systempaths=unconfined` is not needed (M-18). In the pod that is
  `securityContext.seccompProfile.type: Unconfined` on this container, or a
  narrower `Localhost` profile (Docker's default plus the namespace calls),
  whichever the cluster allows. Without it, everything but core-dump
  analysis works.
