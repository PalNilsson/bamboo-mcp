#!/usr/bin/env bash
# Build Docker's env file for the Bamboo MCP container from the shell files the
# host server is started with today.  Run as atlpan.
#
#   make-bamboo-mcp-env.sh <bamboo_env.sh> [<more.env> ...] > bamboo-mcp.env
#
# The files are sourced in a clean shell the way the server's start does it
# today, so quotes and $VAR expansions resolve the same: a *.sh file with a
# plain 'source' (only what it exports counts), any other file (e.g.
# bamboo-rest.env) with 'set -a'.  Every exported variable is written as
# KEY=VALUE, except:
#   - shell and host-only variables (PATH, conda, SSL_CERT_FILE, ...);
#   - the paths the image already sets to the shared layout, unless the file
#     sets them to something else, which is reported for review;
#   - any secret value: those come from /run/secrets/bamboo instead.
# Then one <NAME>_FILE line is added for each file in the secrets directory.
# Notes for review go to stderr; the env file goes to stdout.  Anything the
# sourced files print themselves (an 'echo "... loaded"') also goes to stderr.
set -euo pipefail

SECRETS_DIR=${SECRETS_DIR:-/etc/bamboo/secrets}
[ "$#" -ge 1 ] || { echo "usage: $0 <bamboo_env.sh> [more files ...]" >&2; exit 2; }
for f in "$@"; do [ -r "$f" ] || { echo "cannot read $f" >&2; exit 2; }; done

# file name in the secrets directory -> variable that points at it
declare -A SECRET_FILES=(
  [bigpanda-token]=PANDA_MONITOR_TOKEN_FILE
  [anthropic-api-key]=ANTHROPIC_API_KEY_FILE
  [openai-compat-api-key]=OPENAI_COMPAT_API_KEY_FILE
  [openai-api-key]=OPENAI_API_KEY_FILE
  [opensearch-read-password]=ASKPANDA_OPENSEARCH_FILE
  [opensearch-promptlog-password]=BAMBOO_OPENSEARCH_PROMPTLOG_FILE
  [superuser-password]=BAMBOO_SUPERUSER_PASSWORD_FILE
  [mcp-client-tokens]=BAMBOO_MCP_TOKENS_FILE
)
# Secret values: never written, whatever the source files say.
SECRET_VARS=" PANDA_MONITOR_TOKEN ANTHROPIC_API_KEY OPENAI_API_KEY OPENAI_COMPAT_API_KEY
  GEMINI_API_KEY MISTRAL_API_KEY ASKPANDA_OPENSEARCH BAMBOO_OPENSEARCH_PROMPTLOG
  BAMBOO_SUPERUSER_PASSWORD BAMBOO_MCP_TOKENS BAMBOO_MCP_TOKEN MCP_BEARER_TOKEN PANDA_MCP_TOKEN "
# Set by the image to the shared layout; kept only if the files say otherwise.
declare -A IMAGE_DEFAULTS=(
  [PANDA_DUCKDB_PATH]=/data/bamboo/db/jobs.duckdb
  [CRIC_DUCKDB_PATH]=/data/bamboo/db/cric.db
  [BAMBOO_CHROMA_PATH]=/data/bamboo/db/chromadb-v2
  [BAMBOO_REST_STORE_ROOT]=/data/bamboo/state/rest-analysis
  [BAMBOO_COST_STATE_ROOT]=/data/bamboo/state/cost
  [BAMBOO_CORE_ANALYSIS_ROOT]=/tmp/bamboo/core-analysis
  [ATLAS_LOCAL_ROOT_BASE]=/cvmfs/atlas.cern.ch/repo/ATLASLocalRootBase
  [BAMBOO_HTTP_HOST]=127.0.0.1
  [BAMBOO_HTTP_PORT]=8000
)
is_host_only() {
  case "$1" in
    PATH|PWD|OLDPWD|SHLVL|_|HOME|USER|LOGNAME|SHELL|TERM|LANG|LC_*|HOSTNAME) return 0 ;;
    PYTHONPATH|PYTHONHOME|VIRTUAL_ENV*|CONDA*|_CE_*|MAMBA*|LD_LIBRARY_PATH) return 0 ;;
    SSL_CERT_FILE|SSL_CERT_DIR|REQUESTS_CA_BUNDLE|CURL_CA_BUNDLE) return 0 ;;
    *_FILE) return 1 ;;
  esac
  return 1
}

# Source the files in a clean shell and print the variables they set, NUL-separated.
# shellcheck disable=SC2016  # the single-quoted script expands in the inner shell
dump=$(env -i HOME="$HOME" PATH=/usr/bin:/bin bash -c '
  before=$(compgen -e | sort)
  for __src in "$@"; do
    case "$__src" in
      *.sh) . "$__src" >&2 ;;
      *) set -a; . "$__src" >&2; set +a ;;
    esac
  done
  unset __src
  comm -13 <(printf "%s\n" "$before") <(compgen -e | sort) | while IFS= read -r k; do
    printf "%s=%s\0" "$k" "${!k}"
  done' bash "$@" | base64 -w0)

kept=0
lines=()
while IFS= read -r -d '' pair; do
  key=${pair%%=*}; value=${pair#*=}
  if [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    echo "ERROR   not a variable name: ${key:0:60}" >&2
    exit 1
  fi
  if [[ "$SECRET_VARS" == *" $key "* ]]; then
    echo "SKIPPED $key: a secret value; it comes from $SECRETS_DIR instead" >&2; continue
  fi
  if is_host_only "$key"; then
    echo "skipped $key: host-only" >&2; continue
  fi
  if [[ -n "${SECRET_FILES[*]}" && " ${SECRET_FILES[*]} " == *" $key "* ]]; then
    echo "skipped $key: set from $SECRETS_DIR below" >&2; continue
  fi
  if [[ -n "${IMAGE_DEFAULTS[$key]+x}" ]]; then
    if [[ "$value" == "${IMAGE_DEFAULTS[$key]}" ]]; then
      echo "skipped $key: same as the image default" >&2; continue
    fi
    echo "REVIEW  $key=$value differs from the image default ${IMAGE_DEFAULTS[$key]}" >&2
  fi
  if [[ "$value" == *$'\n'* ]]; then
    echo "ERROR   $key spans several lines; Docker env files need one line (e.g. compact the JSON)" >&2
    exit 1
  fi
  if [[ "$value" == /* && "$value" != /data/bamboo* && "$value" != /tmp/bamboo* \
        && "$value" != /cvmfs/* && "$value" != /run/secrets/* ]]; then
    echo "REVIEW  $key=$value is a path not mounted in the container" >&2
  elif [[ "$value" == ./* || "$value" == ../* || ( "$value" == *.* && "$value" != *[[:space:]:]* \
          && ( "$value" == *.db || "$value" == *.duckdb || "$value" == *.txt || "$value" == *.json || "$value" == *.jsonl ) ) ]]; then
    echo "REVIEW  $key=$value looks like a relative path; the container's working directory is /home/bamboo" >&2
  fi
  lines+=("$key=$value")
  kept=$((kept + 1))
done < <(printf '%s' "$dump" | base64 -d)

# Nothing reaches stdout until every variable has passed, so an error never
# leaves a partial env file behind a redirect.
printf '%s\n' "${lines[@]}"
echo "# Secrets: files in $SECRETS_DIR on the host, /run/secrets/bamboo in the container"
for name in "${!SECRET_FILES[@]}"; do
  if [[ -e "$SECRETS_DIR/$name" ]]; then
    printf '%s=/run/secrets/bamboo/%s\n' "${SECRET_FILES[$name]}" "$name"
  fi
done | sort
echo "kept $kept variable(s); secrets added for the files present in $SECRETS_DIR" >&2
