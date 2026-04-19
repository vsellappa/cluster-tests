#!/usr/bin/env bash
set -euo pipefail

mkdir -p "${OUTPUT_DIR:-/output}"
exec python3 /app/tpcds_runner.py "$@"
