#!/usr/bin/env bash
# Host-side runner for the cluster-tests-tpcds container.
#
# Reads a launcher handoff JSON from --handoff FILE (or '-' for stdin) and
# uses it to drive a TPC-DS benchmark on the runner via SSM, then tears the
# runner's AWS resources down.
#
# Parameter precedence (highest → lowest):
#   1. command-line flags     ( --scale 5 )
#   2. environment variables  ( TPCDS_SCALE_FACTOR=... )
#   3. config file            ( KEY=VALUE, sourced )
#   4. defaults
#   5. interactive prompt (unless --quiet)

set -euo pipefail

IMAGE_NAME_DEFAULT="cluster-tests-tpcds:latest"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CONTAINER_DIR="${SCRIPT_DIR}/container"
OUTPUT_DIR_DEFAULT="${SCRIPT_DIR}/output"

log() { echo "$*" >&2; }
die() { echo "ERROR: $*" >&2; exit 2; }

usage() {
  cat >&2 <<'EOF'
Usage: run.sh [OPTIONS]

Handoff (from ephemeral-ec2-launcher, possibly passed through smoke-tests
--no-teardown):
  --handoff FILE           path to handoff JSON, or '-' for stdin
                           (default: stdin)

Pipeline gate:
  --smoke-exit-code N      exit code from the preceding smoke-tests unit;
                           when != 0 the TPC-DS run aborts and tears down
                           anyway (default: 0)

Benchmark:
  --scale SF               scale factor in GB of generated data
                                                     (TPCDS_SCALE_FACTOR)
  --queries LIST           comma list of TPC-DS query ids, or 'all'
                                                     (TPCDS_QUERIES)
  --query-timeout SEC      per-query timeout                  (TPCDS_QUERY_TIMEOUT)
  --cluster-host HOST      Hive/Impala endpoint               (TPCDS_CLUSTER_HOST)
  --cluster-port PORT      endpoint port (default 10000)      (TPCDS_CLUSTER_PORT)
  --db NAME                database/schema (default: default) (TPCDS_DB)
  --output-dir PATH        host dir for results (default: ./output)

AWS session (required; the container reuses your SSO cache):
  --region REGION          AWS region                         (AWS_REGION)
  --profile NAME           AWS named profile                  (AWS_PROFILE)

Config / runtime:
  -c, --config FILE        source a KEY=VALUE config file
  --image NAME[:TAG]       container image (default: cluster-tests-tpcds:latest)
  --runtime {podman|docker}  force runtime (default: autodetect)
  --build                  build the image before running
  -q, --quiet              no prompts; fail if any required value is unset
  -h, --help               this help

Config file lookup (first match wins, overridable by --config):
  $TPCDS_CONFIG
  ./.tpcds.env
  ${SCRIPT_DIR}/.tpcds.env
  ${XDG_CONFIG_HOME:-$HOME/.config}/cluster-tests-tpcds/config
  /etc/cluster-tests-tpcds/config

Exit codes: Nagios convention — 0 OK, 1 WARN (slow), 2 CRIT (fail), 3 UNKNOWN.
EOF
}

# ---------------------------------------------------------------------------
# arg parsing
# ---------------------------------------------------------------------------
BUILD=0
QUIET=0
CONFIG_FILE=""
IMAGE_NAME=""
FORCED_RUNTIME=""
OUTPUT_DIR=""
HANDOFF_FILE="-"
SMOKE_EXIT_CODE=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --handoff)        HANDOFF_FILE="$2"; shift 2 ;;
    --smoke-exit-code) SMOKE_EXIT_CODE="$2"; shift 2 ;;
    --scale)          TPCDS_SCALE_FACTOR="$2"; shift 2 ;;
    --queries)        TPCDS_QUERIES="$2"; shift 2 ;;
    --query-timeout)  TPCDS_QUERY_TIMEOUT="$2"; shift 2 ;;
    --cluster-host)   TPCDS_CLUSTER_HOST="$2"; shift 2 ;;
    --cluster-port)   TPCDS_CLUSTER_PORT="$2"; shift 2 ;;
    --db)             TPCDS_DB="$2"; shift 2 ;;
    --output-dir)     OUTPUT_DIR="$2"; shift 2 ;;
    --region)         AWS_REGION="$2"; shift 2 ;;
    --profile)        AWS_PROFILE="$2"; shift 2 ;;
    -c|--config)      CONFIG_FILE="$2"; shift 2 ;;
    --image)          IMAGE_NAME="$2"; shift 2 ;;
    --runtime)        FORCED_RUNTIME="$2"; shift 2 ;;
    --build)          BUILD=1; shift ;;
    -q|--quiet)       QUIET=1; shift ;;
    -h|--help)        usage; exit 0 ;;
    -*)               die "unknown option: $1" ;;
    *)                die "unexpected argument: $1" ;;
  esac
done

# ---------------------------------------------------------------------------
# config file
# ---------------------------------------------------------------------------
if [[ -z "${CONFIG_FILE}" ]]; then
  for candidate in \
      "${TPCDS_CONFIG:-}" \
      "./.tpcds.env" \
      "${SCRIPT_DIR}/.tpcds.env" \
      "${XDG_CONFIG_HOME:-$HOME/.config}/cluster-tests-tpcds/config" \
      "/etc/cluster-tests-tpcds/config" ; do
    if [[ -n "${candidate}" && -r "${candidate}" ]]; then
      CONFIG_FILE="${candidate}"
      break
    fi
  done
fi

if [[ -n "${CONFIG_FILE}" ]]; then
  [[ -r "${CONFIG_FILE}" ]] || die "config file not readable: ${CONFIG_FILE}"
  KEYS=( AWS_REGION AWS_PROFILE TPCDS_SCALE_FACTOR TPCDS_QUERIES \
         TPCDS_QUERY_TIMEOUT TPCDS_CLUSTER_HOST TPCDS_CLUSTER_PORT TPCDS_DB )
  declare -A _PRE
  for k in "${KEYS[@]}"; do _PRE[$k]="${!k-}"; done
  set -a
  # shellcheck disable=SC1090
  source "${CONFIG_FILE}"
  set +a
  for k in "${KEYS[@]}"; do
    if [[ -n "${_PRE[$k]:-}" ]]; then export "$k=${_PRE[$k]}"; fi
  done
  unset _PRE KEYS
  log ">> Loaded config from ${CONFIG_FILE}"
fi

# ---------------------------------------------------------------------------
# runtime detection
# ---------------------------------------------------------------------------
RUNTIME="${FORCED_RUNTIME:-${CONTAINER_RUNTIME:-}}"
if [[ -z "${RUNTIME}" ]]; then
  if command -v podman >/dev/null 2>&1; then RUNTIME=podman
  elif command -v docker >/dev/null 2>&1; then RUNTIME=docker
  else die "neither podman nor docker found on PATH"
  fi
fi
command -v "${RUNTIME}" >/dev/null 2>&1 || die "runtime '${RUNTIME}' not on PATH"

: "${IMAGE_NAME:=${IMAGE_NAME_DEFAULT}}"
: "${OUTPUT_DIR:=${OUTPUT_DIR_DEFAULT}}"

# ---------------------------------------------------------------------------
# build
# ---------------------------------------------------------------------------
if [[ "${BUILD}" -eq 1 ]]; then
  log ">> Building ${IMAGE_NAME} with ${RUNTIME}"
  # Build noise goes to stderr; stdout is reserved for the Nagios one-liner.
  "${RUNTIME}" build \
    --build-arg IMAGE_CREATED="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    --build-arg IMAGE_REVISION="$(git -C "${SCRIPT_DIR}" rev-parse --short HEAD 2>/dev/null || echo local)" \
    -t "${IMAGE_NAME}" \
    "${CONTAINER_DIR}" >&2
fi

if ! "${RUNTIME}" image inspect "${IMAGE_NAME}" >/dev/null 2>&1; then
  die "image '${IMAGE_NAME}' not found locally. Rerun with --build to build it (see --help)."
fi

# ---------------------------------------------------------------------------
# fill remaining required values
# ---------------------------------------------------------------------------
need() {
  local name="$1" def="${2:-}"
  if [[ -n "${!name:-}" ]]; then return 0; fi
  if [[ -n "${def}" ]]; then export "${name}=${def}"; return 0; fi
  if [[ "${QUIET}" -eq 1 ]]; then die "required parameter ${name} not set (and --quiet given)"; fi
  local val
  read -r -p "${name}: " val </dev/tty
  [[ -n "${val}" ]] || die "${name} is required"
  export "${name}=${val}"
}

need AWS_REGION
need AWS_PROFILE
need TPCDS_SCALE_FACTOR "1"
need TPCDS_QUERIES "1,3,7,19,26,34,42,52,55,68"
need TPCDS_QUERY_TIMEOUT "300"
need TPCDS_CLUSTER_HOST
need TPCDS_CLUSTER_PORT "10000"
need TPCDS_DB "default"

mkdir -p "${OUTPUT_DIR}" || die "cannot create ${OUTPUT_DIR}"

# ---------------------------------------------------------------------------
# stage the handoff JSON
# ---------------------------------------------------------------------------
HANDOFF_STAGE=""
if [[ "${HANDOFF_FILE}" == "-" ]]; then
  if [[ -t 0 ]]; then
    die "no handoff provided. Pipe launcher/smoke-tests output in or pass --handoff FILE."
  fi
  HANDOFF_STAGE="$(mktemp -t tpcds-handoff.XXXXXX)"
  trap 'rm -f "${HANDOFF_STAGE}"' EXIT
  cat > "${HANDOFF_STAGE}"
  if [[ ! -s "${HANDOFF_STAGE}" ]]; then
    die "handoff on stdin was empty. Did the previous unit succeed?"
  fi
  HANDOFF_ABS="${HANDOFF_STAGE}"
else
  [[ -r "${HANDOFF_FILE}" ]] || die "handoff file not readable: ${HANDOFF_FILE}"
  [[ -s "${HANDOFF_FILE}" ]] || die "handoff file is empty: ${HANDOFF_FILE}"
  HANDOFF_ABS="$(readlink -f "${HANDOFF_FILE}")"
fi

# ---------------------------------------------------------------------------
# assemble runtime flags
# ---------------------------------------------------------------------------
RUN_FLAGS=(
  --rm
  -i
  -e "AWS_REGION=${AWS_REGION}"
  -e "AWS_DEFAULT_REGION=${AWS_REGION}"
  -e "AWS_PROFILE=${AWS_PROFILE}"
  -e "TPCDS_SCALE_FACTOR=${TPCDS_SCALE_FACTOR}"
  -e "TPCDS_QUERIES=${TPCDS_QUERIES}"
  -e "TPCDS_QUERY_TIMEOUT=${TPCDS_QUERY_TIMEOUT}"
  -e "TPCDS_CLUSTER_HOST=${TPCDS_CLUSTER_HOST}"
  -e "TPCDS_CLUSTER_PORT=${TPCDS_CLUSTER_PORT}"
  -e "TPCDS_DB=${TPCDS_DB}"
  -v "${HOME}/.aws:/home/tpcds/.aws:ro"
  -v "${OUTPUT_DIR}:/output:rw"
)

HOST_UID="$(id -u)"
HOST_GID="$(id -g)"
if [[ "${RUNTIME}" == "podman" ]]; then
  if podman run --rm --userns=keep-id:uid=10001,gid=10001 alpine true >/dev/null 2>&1; then
    RUN_FLAGS+=( --userns=keep-id:uid=10001,gid=10001 )
  else
    log "NOTE: podman < 4.3 detected; falling back to --user ${HOST_UID}:${HOST_GID}"
    RUN_FLAGS+=( --user "${HOST_UID}:${HOST_GID}" )
  fi
else
  RUN_FLAGS+=( --user "${HOST_UID}:${HOST_GID}" )
fi

log ">> Runtime:  ${RUNTIME}"
log ">> Image:    ${IMAGE_NAME}"
log ">> Output:   ${OUTPUT_DIR}"
log ">> Scale:    SF=${TPCDS_SCALE_FACTOR}  queries=${TPCDS_QUERIES}"
log ">> Endpoint: ${TPCDS_CLUSTER_HOST}:${TPCDS_CLUSTER_PORT}  db=${TPCDS_DB}"
log ">> Smoke exit gate: ${SMOKE_EXIT_CODE}"

set +e
"${RUNTIME}" run "${RUN_FLAGS[@]}" "${IMAGE_NAME}" \
    --smoke-exit-code "${SMOKE_EXIT_CODE}" \
    < "${HANDOFF_ABS}"
RC=$?
set -e

case "${RC}" in
  0) log "Exit: 0 (OK)" ;;
  1) log "Exit: 1 (WARNING)" ;;
  2) log "Exit: 2 (CRITICAL)" ;;
  3) log "Exit: 3 (UNKNOWN)" ;;
  *) log "Exit: ${RC}" ;;
esac
exit "${RC}"
