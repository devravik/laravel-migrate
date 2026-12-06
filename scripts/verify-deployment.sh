#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <target-dir> [extra generator.py verify flags...]" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [[ "${1:-}" == -* ]]; then
  exec python3 "${ROOT_DIR}/engine/deployment-generator/generator.py" verify "$@"
else
  TARGET_DIR="$1"
  shift
  exec python3 "${ROOT_DIR}/engine/deployment-generator/generator.py" verify --target "${TARGET_DIR}" "$@"
fi
