#!/usr/bin/env bash
# End-to-end orchestrator for the three composable cluster-tests units:
#
#   1. launcher/    provisions an ephemeral EC2 runner, emits handoff.json
#   2. smoke-tests/ consumes handoff.json, runs the smoke probe, --no-teardown
#   3. tpcds/       consumes handoff.json, runs TPC-DS, tears the runner down
#
# Each unit reads its own .env file (override with -l, -s, -t). All unit
# logs stream to the terminal on stderr; only JSON flows on stdout between
# units. The script's own exit code is the TPC-DS exit code (Nagios convention).

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LAUNCHER_ENV="${SCRIPT_DIR}/launcher/.launcher.env"
SMOKE_ENV="${SCRIPT_DIR}/smoke-tests/.smoke.env"
TPCDS_ENV="${SCRIPT_DIR}/tpcds/.tpcds.env"
HANDOFF_FILE=""
EXTRA_LAUNCHER_FLAGS=()
EXTRA_SMOKE_FLAGS=()
EXTRA_TPCDS_FLAGS=()
KEEP_HANDOFF=0

log() { echo "$*" >&2; }
die() { echo "ERROR: $*" >&2; exit 2; }

usage() {
  cat >&2 <<'EOF'
Usage: run_pipeline.sh [OPTIONS]

  -l, --launcher-env FILE   env file for launcher   (default: ./launcher/.launcher.env)
  -s, --smoke-env FILE      env file for smoke-tests (default: ./smoke-tests/.smoke.env)
  -t, --tpcds-env FILE      env file for tpcds      (default: ./tpcds/.tpcds.env)
  --handoff-file PATH       where to stage the handoff JSON (default: mktemp)
  --keep-handoff            do not delete the staged handoff file on exit
  -h, --help                this help

Any argument after `--` is forwarded as extra flags to every unit (use
sparingly; unit-specific flags belong in the per-unit env file).

Exit code: follows the tpcds unit (Nagios convention — 0/1/2/3).
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    -l|--launcher-env) LAUNCHER_ENV="$2"; shift 2 ;;
    -s|--smoke-env)    SMOKE_ENV="$2"; shift 2 ;;
    -t|--tpcds-env)    TPCDS_ENV="$2"; shift 2 ;;
    --handoff-file)    HANDOFF_FILE="$2"; shift 2 ;;
    --keep-handoff)    KEEP_HANDOFF=1; shift ;;
    -h|--help)         usage; exit 0 ;;
    --)                shift
                       EXTRA_LAUNCHER_FLAGS+=("$@"); EXTRA_SMOKE_FLAGS+=("$@"); EXTRA_TPCDS_FLAGS+=("$@")
                       break ;;
    *)                 die "unexpected argument: $1 (see --help)" ;;
  esac
done

[[ -r "${LAUNCHER_ENV}" ]] || die "launcher env not readable: ${LAUNCHER_ENV}"
[[ -r "${SMOKE_ENV}"    ]] || die "smoke env not readable: ${SMOKE_ENV}"
[[ -r "${TPCDS_ENV}"    ]] || die "tpcds env not readable: ${TPCDS_ENV}"

for unit in launcher smoke-tests tpcds; do
  [[ -x "${SCRIPT_DIR}/${unit}/run.sh" ]] \
    || die "${unit}/run.sh not found or not executable"
done

if [[ -z "${HANDOFF_FILE}" ]]; then
  HANDOFF_FILE="$(mktemp -t cluster-tests-handoff.XXXXXX)"
fi
if [[ "${KEEP_HANDOFF}" -eq 0 ]]; then
  trap 'rm -f "${HANDOFF_FILE}"' EXIT
fi

# ---------------------------------------------------------------------------
# 1. launcher — produces handoff.json
# ---------------------------------------------------------------------------
log "=============================================================="
log " [1/3] launcher — provisioning ephemeral EC2 runner"
log "=============================================================="
set +e
"${SCRIPT_DIR}/launcher/run.sh" -c "${LAUNCHER_ENV}" \
    "${EXTRA_LAUNCHER_FLAGS[@]}" \
    > "${HANDOFF_FILE}"
LAUNCHER_EXIT=$?
set -e
if [[ "${LAUNCHER_EXIT}" -ne 0 ]]; then
  log "launcher failed with exit ${LAUNCHER_EXIT}; aborting pipeline."
  exit "${LAUNCHER_EXIT}"
fi
[[ -s "${HANDOFF_FILE}" ]] || die "launcher produced empty handoff file"
log "staged handoff at ${HANDOFF_FILE}"

# ---------------------------------------------------------------------------
# 2. smoke-tests --no-teardown (runner survives for tpcds)
# ---------------------------------------------------------------------------
log "=============================================================="
log " [2/3] smoke-tests — probing cluster (runner kept alive)"
log "=============================================================="
set +e
"${SCRIPT_DIR}/smoke-tests/run.sh" -c "${SMOKE_ENV}" \
    --handoff "${HANDOFF_FILE}" \
    --no-teardown \
    "${EXTRA_SMOKE_FLAGS[@]}" \
    > /dev/null   # stdout is the re-emitted handoff (we already have it)
SMOKE_EXIT=$?
set -e
log "smoke-tests exited with ${SMOKE_EXIT}"

# ---------------------------------------------------------------------------
# 3. tpcds — benchmark, then tear down the runner
# ---------------------------------------------------------------------------
log "=============================================================="
log " [3/3] tpcds — benchmark + teardown"
log "=============================================================="
set +e
"${SCRIPT_DIR}/tpcds/run.sh" -c "${TPCDS_ENV}" \
    --handoff "${HANDOFF_FILE}" \
    --smoke-exit-code "${SMOKE_EXIT}" \
    "${EXTRA_TPCDS_FLAGS[@]}"
TPCDS_EXIT=$?
set -e
log "tpcds exited with ${TPCDS_EXIT}"

# ---------------------------------------------------------------------------
# Summary banner
# ---------------------------------------------------------------------------
status_label() {
  case "$1" in
    0) echo "OK" ;;
    1) echo "WARNING" ;;
    2) echo "CRITICAL" ;;
    3) echo "UNKNOWN" ;;
    *) echo "EXIT=$1" ;;
  esac
}
log ""
log "=============================================================="
log " Pipeline summary"
log "=============================================================="
log "  launcher   : $(status_label "${LAUNCHER_EXIT}") (exit ${LAUNCHER_EXIT})"
log "  smoke-tests: $(status_label "${SMOKE_EXIT}") (exit ${SMOKE_EXIT})"
log "  tpcds      : $(status_label "${TPCDS_EXIT}") (exit ${TPCDS_EXIT})"
log "  handoff    : ${HANDOFF_FILE}$([[ "${KEEP_HANDOFF}" -eq 1 ]] && echo ' (kept)' || echo ' (removed on exit)')"
log "=============================================================="

exit "${TPCDS_EXIT}"
