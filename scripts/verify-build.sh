#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <target-dir> <go|rust|custom-kind> [workspace-dir] [output-json] [framework-intel-json] | $0 <run-gates flags...>" >&2
  exit 2
fi

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT_DIR="$(cd -P "${SCRIPT_DIR}/.." && pwd -P)"

if [[ "${1:-}" == -* ]]; then
  exec python3 "${ROOT_DIR}/engine/target-adapters/adapter.py" run-gates "$@"
fi

case "${1:-}" in
  run-gates|inspect|check-php-independence)
    exec python3 "${ROOT_DIR}/engine/target-adapters/adapter.py" "$@"
    ;;
esac

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <target-dir> <go|rust|custom-kind> [workspace-dir] [output-json] [framework-intel-json] | $0 <run-gates flags...>" >&2
  exit 2
fi

TARGET_DIR="$1"
KIND="$2"
shift 2
ARGS=(run-gates --target "${TARGET_DIR}" --kind "${KIND}")

if [ "$#" -gt 0 ] && [[ "${1}" != -* ]]; then
  ARGS+=(--workspace "$1")
  shift
fi

if [ "$#" -gt 0 ] && [[ "${1}" != -* ]]; then
  ARGS+=(--output "$1")
  shift
fi

if [ "$#" -gt 0 ] && [[ "${1}" != -* ]]; then
  ARGS+=(--framework-intel "$1")
  shift
fi

exec python3 "${ROOT_DIR}/engine/target-adapters/adapter.py" "${ARGS[@]}" "$@"
