#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <target-dir> <go|rust> [output-dir]" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
TARGET_DIR="$1"
KIND="$2"
OUTPUT_DIR="${3:-}"

if [ -n "${OUTPUT_DIR}" ]; then
  exec python3 "${ROOT_DIR}/engine/framework-intelligence/discover.py" \
    --target "${TARGET_DIR}" \
    --kind "${KIND}" \
    --output "${OUTPUT_DIR}"
else
  exec python3 "${ROOT_DIR}/engine/framework-intelligence/discover.py" \
    --target "${TARGET_DIR}" \
    --kind "${KIND}"
fi
