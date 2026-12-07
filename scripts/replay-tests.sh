#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <contracts-dir> [target-url] [output-json] [runner.py flags...] | $0 <runner.py flags...>" >&2
  exit 2
fi

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT_DIR="$(cd -P "${SCRIPT_DIR}/.." && pwd -P)"

if [[ "${1:-}" == -* ]]; then
  exec python3 "${ROOT_DIR}/engine/differential-runner/runner.py" "$@"
fi

CONTRACTS_DIR="$1"
shift
ARGS=(--contracts-dir "${CONTRACTS_DIR}")

if [ "$#" -gt 0 ] && [[ "${1}" != -* ]]; then
  ARGS+=(--target-url "$1")
  shift
fi

if [ "$#" -gt 0 ] && [[ "${1}" != -* ]]; then
  ARGS+=(--output "$1")
  shift
fi

exec python3 "${ROOT_DIR}/engine/differential-runner/runner.py" "${ARGS[@]}" "$@"
