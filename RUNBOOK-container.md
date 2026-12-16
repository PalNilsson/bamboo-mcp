# Runbook: the Bamboo MCP container on aipanda033

How to set up, run, update and check the Bamboo MCP image on aipanda033
(Stage A). What the image contains and why is in
[README-container.md](./README-container.md).

---

## Conventions

| | |
|---|---|
| Container | `bamboo-mcp` |
| Image | `registry.cern.ch/askpanda/bamboo-mcp:<version>-<12-char commit>` |
| Checkout | `/data/bamboo/bamboo-mcp` (owned by atlpan) |
| Configuration | `/data/bamboo/config/bamboo-mcp.env` (no secrets in it) |
| Secrets | `/etc/bamboo/secrets/` on the host, `/run/secrets/bamboo/` in the container |
| State | `/data/bamboo/state/` (REST store, cost counter) |
| Endpoints | `http://127.0.0.1:8000/mcp`, `/healthz`, `/readyz`, `/api/v1/…` |

- **Docker commands run as root.** atlpan is not in the `docker` group, and in
  an ordinary user's shell `docker` may be Podman's emulation with storage on
  AFS. Never build or run there.
- **The container's processes run as atlpan** (`--user 29817:1307`).
- **Never run the host server and the container at once:** both bind port
  8000 on the host network.
- The container's clock is UTC.

In every new root shell, paste this first:

```bash
IMAGE=registry.cern.ch/askpanda/bamboo-mcp
COMMON=(
  --network host                        # the host firewall blocks Docker's bridge network, DNS included
  --user 29817:1307 --group-add 0       # atlpan; group 0 gives access to $HOME in the image
  --pid=host                            # core-reaper (services) must see this server's worker PIDs
  -v /data/bamboo:/data/bamboo
  -v /tmp/bamboo:/tmp/bamboo
  --mount type=bind,source=/cvmfs,target=/cvmfs,readonly,bind-propagation=rslave
  --mount type=bind,source=/etc/bamboo/secrets,target=/run/secrets/bamboo,readonly   # the directory, never single files
  --env-file /data/bamboo/config/bamboo-mcp.env
)
LONG_RUNNING=(--restart unless-stopped --stop-timeout 30 --log-opt max-size=50m --log-opt max-file=3)
CORE_DUMP_OPTS=(--security-opt seccomp=unconfined)   # core-dump analysis: Apptainer needs a user namespace (M-18)
RUNNING_TAG=$(docker inspect -f '{{.Config.Image}}' bamboo-mcp 2>/dev/null); echo "running: ${RUNNING_TAG:-none}"
```

- The secrets directory is mounted whole, so a file replaced by an editor
  (write a new file, rename it over the old one) is seen by the container.
- `--env-file` is read by Docker on the host, so the file is not mounted.
- `CORE_DUMP_OPTS` lifts Docker's seccomp filter, which otherwise forbids the
  user namespace that Apptainer (started from CVMFS by core-dump analysis)
  creates. The processes still run as atlpan with no added privileges. Leave
  it out (`CORE_DUMP_OPTS=()`) to keep the filter; core-dump analysis then
  fails with `Failed to create user namespace: not allowed`, and everything
  else works.

---

## One-time setup

### 1. Secrets, as root

The directory already exists for the services' BigPanDA token. Add a file per
secret the server uses (see the table in README-container.md). This reads the
value without echoing it and without it entering shell history:

```bash
put_secret() {   # $1 = file name
  ( umask 077; IFS= read -rsp "$1: " v; echo; printf '%s\n' "$v" > "/etc/bamboo/secrets/$1" )
  chown 29817:0 "/etc/bamboo/secrets/$1"; chmod 0400 "/etc/bamboo/secrets/$1"
}
put_secret anthropic-api-key
put_secret openai-compat-api-key            # CERN gateway, if used
put_secret opensearch-read-password
put_secret opensearch-promptlog-password    # only if prompt logging is wanted
install -o 29817 -g 0 -m 0400 /data/bamboo/state/tokens.txt /etc/bamboo/secrets/mcp-client-tokens
ls -l /etc/bamboo/secrets/                  # every file: -r-------- atlpan
```

The values are the ones in today's `bamboo-mcp.env`. Once the container works,
remove them from that file.

### 2. The env file, as atlpan

`/data/bamboo/config/bamboo-mcp.env` holds everything that is not a secret.
Start from the non-secret lines of today's `bamboo-mcp.env` and
`/data/bamboo/state/bamboo-rest.env`, then add the `_FILE` variables:

```bash
# Secrets: paths inside the container
PANDA_MONITOR_TOKEN_FILE=/run/secrets/bamboo/bigpanda-token
ANTHROPIC_API_KEY_FILE=/run/secrets/bamboo/anthropic-api-key
ASKPANDA_OPENSEARCH_FILE=/run/secrets/bamboo/opensearch-read-password
BAMBOO_MCP_TOKENS_FILE=/run/secrets/bamboo/mcp-client-tokens

# REST facade
BAMBOO_REST_ENABLED=1

# Plugin and LLM (copy the values in use today)
ASKPANDA_PLUGIN=atlas
LLM_DEFAULT_PROVIDER=anthropic
LLM_DEFAULT_MODEL=claude-sonnet-4-6
# … and the rest: BAMBOO_CHROMA_COLLECTION_MAP, PANDA_MCP_BASE_URL, tracing, …
```

Docker's env-file format differs from a shell file:
- no `export`, and no quotes: `KEY="v"` gives the value `"v"`, quotes included;
- one line per variable, so `BAMBOO_CHROMA_COLLECTION_MAP` must be one line of
  JSON;
- `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` and `ASKPANDA_OPENSEARCH_CA` must
  **not** be set: the image points them at the CA bundle the entrypoint builds
  from CVMFS, and setting `SSL_CERT_FILE` to another file switches that off;
- no `ANTHROPIC_API_KEY=` or other secret values.

Paths (`PANDA_DUCKDB_PATH`, `BAMBOO_REST_STORE_ROOT`, …) have the right
defaults in the image and need not be set.

### 3. The `/tmp/bamboo` directories, as root

Core-dump analysis creates its workspaces in `/tmp/bamboo/core-analysis`,
shared with the services' core-reaper. When `/tmp/bamboo` does not exist, for
example after a reboot cleared `/tmp`, Docker creates it as root at the next
container start, and the first analysis fails with `[Errno 13] Permission
denied: '/tmp/bamboo/core-analysis'`. Let systemd keep both directories in
place and owned by atlpan, and exempt them from the usual clean-up of old
files in `/tmp`:

```bash
cat > /etc/tmpfiles.d/bamboo.conf <<'EOF'
d /tmp/bamboo               0775 atlpan zp -
d /tmp/bamboo/core-analysis 0775 atlpan zp -
EOF
systemd-tmpfiles --create /etc/tmpfiles.d/bamboo.conf
ls -ld /tmp/bamboo /tmp/bamboo/core-analysis      # both: atlpan zp, drwxrwxr-x
```

Nothing removes finished workspaces: core-reaper only reports what it could
remove (its log says "could have removed"). Check now and then, and before a
core-dump analysis (see "Core dumps and disk space").

---

## First start: from the host server to the container

**1. Build** (see "Update after a code change", steps 1 – 2), then check the
image:

```bash
docker run --rm --entrypoint cat "$NEW_TAG" /opt/bamboo/build-info.json
```

**2. Check the secrets and certificates from inside the image, before
switching.** This prints only "set" or "MISSING", never a value:

```bash
docker run --rm "${COMMON[@]}" "$NEW_TAG" python -c '
from bamboo.credentials import get_secret
for n in ("PANDA_MONITOR_TOKEN", "ANTHROPIC_API_KEY", "OPENAI_COMPAT_API_KEY",
          "ASKPANDA_OPENSEARCH", "BAMBOO_OPENSEARCH_PROMPTLOG"):
    try:
        state = "set" if get_secret(n) else "not configured"
    except Exception as exc:
        state = f"ERROR {exc}"
    print(f"{n:30} {state}")'

docker run --rm "${COMMON[@]}" "$NEW_TAG" python -c '
import os, socket, ssl
ctx = ssl.create_default_context(cafile=os.environ["SSL_CERT_FILE"])
for host, port in [("bigpanda.cern.ch", 443), ("os-atlas.cern.ch", 443), ("aipanda120.cern.ch", 8443),
                   ("aigw.cern.ch", 443), ("api.anthropic.com", 443), ("raw.githubusercontent.com", 443)]:
    try:
        with socket.create_connection((host, port), timeout=10) as s, ctx.wrap_socket(s, server_hostname=host) as t:
            issuer = dict(x[0] for x in t.getpeercert()["issuer"]).get("commonName")
        print(f"{host:28} OK   issuer: {issuer}")
    except Exception as exc:
        print(f"{host:28} FAIL {type(exc).__name__}: {exc}")'
```

- The first line of each run is the entrypoint's report: `CA bundle …:
  system CAs + N CERN CA file(s)`. N must be at least 1.
- Every host must say `OK`. A `FAIL` with `CERTIFICATE_VERIFY_FAILED` on a
  CERN host means its CA is not among the `CERN*.pem` files in CVMFS; list
  them with `ls /cvmfs/grid.cern.ch/etc/grid-security/certificates/CERN*`.

**3. Stop the host server** (as atlpan, in the shell or `screen` it runs in),
then check nothing holds port 8000:

```bash
pgrep -af 'bamboo.server_http'      # must print nothing
ss -ltnp | grep ':8000 '            # must print nothing
```

Streamlit on the host can keep running: it talks to whatever answers on
`localhost:8000`.

**4. Start the container:**

```bash
docker run -d --name bamboo-mcp "${COMMON[@]}" "${LONG_RUNNING[@]}" "${CORE_DUMP_OPTS[@]}" "$NEW_TAG"
```

**5. Check it** with the commands under "Is it running and healthy?", then run
one real analysis through the REST facade. The client token is read from its
file, so it is not on the command line:

```bash
TOKEN_HDR=$(awk -F': *' '!/^#/ && NF==2 {print "Authorization: Bearer " $2; exit}' /etc/bamboo/secrets/mcp-client-tokens)
curl -sS http://127.0.0.1:8000/api/v1/capabilities -H @<(printf '%s\n' "$TOKEN_HDR"); echo
unset TOKEN_HDR
```

Then ask a few questions in Streamlit that use each data source: a job's
failure (BigPanDA and the LLM), a queue (CRIC), a jobs-database question
(DuckDB), a documentation question (ChromaDB), and a Harvester question
(OpenSearch).

**Back to the host server:** `docker stop bamboo-mcp`, then start
`python -m bamboo.server_http` as before. Nothing on `/data/bamboo` changes
format: duckdb and chromadb are the same versions in both.

---

## Is it running and healthy?

```bash
docker ps --filter name=bamboo-mcp                       # STATUS ends in (healthy)
curl -s http://127.0.0.1:8000/healthz; echo              # ok
curl -s http://127.0.0.1:8000/readyz; echo               # "ready": true, and the data files "present"
docker exec bamboo-mcp cat /opt/bamboo/build-info.json   # version, commit, lock and model hashes
```

- **`(healthy)`** comes from the image's `HEALTHCHECK` on `/healthz`.
- **`/readyz`** returns 503 when `ASKPANDA_PLUGIN` names a plugin with no
  tools in the image. `"missing"` data files do not make it 503; they mean
  the services have not written them yet, or a path is wrong.

## Logs

```bash
docker logs --since 1h bamboo-mcp                 # server output and the entrypoint's CA report
docker logs bamboo-mcp 2>&1 | grep 'Secret '      # which source each secret came from (logged on first use)
docker logs -f bamboo-mcp                         # follow; Ctrl-C stops following, not the container
```

---

## Start, stop, restart

```bash
docker stop bamboo-mcp
docker start bamboo-mcp
docker restart bamboo-mcp      # same container, same configuration
```

- **After editing the env file,** re-create the container ("Start from
  scratch"): Docker reads `--env-file` only when the container is created.
- **After replacing a secret file,** the BigPanDA token is picked up by the
  next request. LLM and OpenSearch keys are read when their client is first
  built, so restart the container.
- **After a reboot** the container comes back by itself
  (`--restart unless-stopped`).

### Start from scratch, with a given image

```bash
TAG=$IMAGE:<version>-<commit>
docker rm -f bamboo-mcp 2>/dev/null
docker run -d --name bamboo-mcp "${COMMON[@]}" "${LONG_RUNNING[@]}" "${CORE_DUMP_OPTS[@]}" "$TAG"
```

---

## Update after a code change

**1. Pull, as atlpan:**

```bash
cd /data/bamboo/bamboo-mcp && git pull && git status --short --untracked-files=no   # must print nothing
```

**2. Build, as root:**

```bash
git config --global --add safe.directory /data/bamboo/bamboo-mcp     # once per host
cd /data/bamboo/bamboo-mcp
df -h /                                                              # the build needs a few GB free
IMAGE=$IMAGE docker/build.sh --network host
NEW_TAG=$IMAGE:$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -1)-$(git rev-parse --short=12 HEAD)
docker image ls "$IMAGE"                                             # $NEW_TAG must be listed
```

**3. Check no secret is in the image:**

```bash
docker run --rm --network host --entrypoint sh "$NEW_TAG" -c \
  'env | grep -iE "key|token|passw|secret" ; ls /run/secrets 2>&1'
```

Expect no variable from `env`, and `/run/secrets` not to exist: secrets
arrive only through the mount at run time.

**4. Switch, keeping the old container for a rollback:**

```bash
OLD_TAG=$(docker inspect -f '{{.Config.Image}}' bamboo-mcp); echo "$OLD_TAG"
docker stop bamboo-mcp && docker rename bamboo-mcp bamboo-mcp-old
docker run -d --name bamboo-mcp "${COMMON[@]}" "${LONG_RUNNING[@]}" "${CORE_DUMP_OPTS[@]}" "$NEW_TAG"
docker ps --filter name=bamboo-mcp                    # (healthy) within a minute
curl -s http://127.0.0.1:8000/readyz; echo
docker rm bamboo-mcp-old
```

**5. Push, then log out of the registry:**

```bash
docker login registry.cern.ch
docker push "$NEW_TAG"
docker logout registry.cern.ch         # login stores the secret unencrypted in /root/.docker/config.json
```

**6. Free disk space,** keeping the new image and the one before it.
`-a` drops all of the build cache, not only unused layers: a build leaves
several GB there, and `/` is shared by everything on this host (the next
build is slower, nothing else changes):

```bash
docker builder prune -a -f
docker image ls "$IMAGE"
docker image rm <tag older than $OLD_TAG>
df -h /
```

### Roll back

```bash
docker rm -f bamboo-mcp
docker rename bamboo-mcp-old bamboo-mcp 2>/dev/null && docker start bamboo-mcp \
  || docker run -d --name bamboo-mcp "${COMMON[@]}" "${LONG_RUNNING[@]}" "${CORE_DUMP_OPTS[@]}" "$OLD_TAG"
```

---

## The UIs in the container (manual testing only)

The image also runs Streamlit and the Textual TUI. They are clients of the
server and connect to `http://localhost:8000/mcp` by default (`MCP_URL`).

```bash
# Streamlit on port 8501, reached from your laptop through the usual SSH tunnel
docker run -d --name bamboo-mcp-ui "${COMMON[@]}" "$NEW_TAG" streamlit
docker rm -f bamboo-mcp-ui                          # when done

# The TUI, interactively
docker run --rm -it "${COMMON[@]}" "$NEW_TAG" tui
```

Stop the host Streamlit first: both use port 8501.

---

## Core dumps and disk space

A core-dump analysis checks free space first and refuses to start without
room for the core file plus a reserve; its message gives both, e.g.
`352.4 MB free but 7.8 GB required (2.5 GB core + 5.4 GB reserve)`. The
workspaces are on `/`, which `/data` shares on aipanda033. To see what holds
the space (as root):

```bash
df -h /
for d in /tmp/bamboo/core-analysis/job-*/; do
  state=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("state","?"))' \
          "$d/.bamboo-core-analysis.json" 2>/dev/null || echo no-manifest)
  printf '%8s  %-12s %s\n' "$(du -sh "$d" | cut -f1)" "$state" "$d"
done | sort -h
docker system df
```

- Workspaces in state `complete` or `failed`, and ones with no manifest, can
  be removed: `rm -rf /tmp/bamboo/core-analysis/job-<pandaid>`. Leave the ones
  in `queued`, `preparing`, `downloading` or `analyzing`: a job is using them.
- Docker's build cache is usually the largest reclaimable item after a build
  (`docker builder prune -a -f`).

## `docker exec` and the CA bundle

The image points `SSL_CERT_FILE`, `REQUESTS_CA_BUNDLE` and
`ASKPANDA_OPENSEARCH_CA` at `/tmp/bamboo-ca/ca-bundle.pem`, and the entrypoint
rewrites that file at start-up with the CERN CAs. So a command run with
`docker exec bamboo-mcp …` verifies TLS exactly as the server does; nothing has
to be passed with `-e`.

## Troubleshooting

| Symptom | Likely cause |
|---|---|
| `/readyz` is 503, `no tools installed for ASKPANDA_PLUGIN=…` | the plugin name in the env file is wrong (`atlas`, `epic`) |
| `/readyz` shows a data file `"missing"` | the services have not written it yet, or the path variable in the env file is wrong |
| `Secret … points at …, which cannot be used: file not found` | the `_FILE` path is wrong, or the secrets directory is not mounted |
| `… permission denied` on a secret | the file is not owned by 29817 or not readable by it (`chown 29817:0`, `chmod 0400`) |
| `BigPanDA returned an HTML page instead of data` | the BigPanDA token is missing, wrong, or not accepted by that endpoint |
| `CERTIFICATE_VERIFY_FAILED` / `self-signed certificate in certificate chain` | the entrypoint found no CERN CA in CVMFS (see the start of `docker logs`), or a CA variable is set in the env file; for OpenSearch the log also says `OpenSearch CA file … does not exist` |
| The container exits at once with code 70 | the entrypoint's log says which: the image's system CA bundle is missing (rebuild), or the CA bundle cannot be written (the container runs without group 0) |
| `Address already in use` | the host server, or another container, still holds port 8000 |
| Core-dump analysis: `Failed to create user namespace: not allowed` | the container was started without `CORE_DUMP_OPTS` |
| Core-dump analysis: `Couldn't determine user account information: user: unknown userid` | the container runs as a UID the image has no entry for (the entrypoint warns at start); rebuild with `--build-arg RUNTIME_UID=… RUNTIME_GID=…` |
| Core-dump analysis: Apptainer not found | `/cvmfs` is not mounted, or the automount has not been triggered (`ls /cvmfs/atlas.cern.ch` on the host) |
