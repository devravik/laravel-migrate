#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <contracts-dir> <target-url> [output-json] | $0 <runner.py flags...>" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ "${1:-}" == -* ]]; then
  exec python3 "${ROOT_DIR}/engine/differential-runner/runner.py" "$@"
elif [ "$#" -lt 2 ]; then
  echo "Usage: $0 <contracts-dir> <target-url> [output-json]" >&2
  exit 2
elif [ -n "${3:-}" ]; then
  CONTRACTS_DIR="$1"
  TARGET_URL="$2"
  OUTPUT_JSON="$3"
  shift 3
  exec python3 "${ROOT_DIR}/engine/differential-runner/runner.py" \
    --contracts-dir "${CONTRACTS_DIR}" --target-url "${TARGET_URL}" --output "${OUTPUT_JSON}" "$@"
else
  CONTRACTS_DIR="$1"
  TARGET_URL="$2"
  shift 2
  exec python3 "${ROOT_DIR}/engine/differential-runner/runner.py" \
    --contracts-dir "${CONTRACTS_DIR}" --target-url "${TARGET_URL}" "$@"
fi
