#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <contracts-dir> <target-url> [output-json]" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [ -n "${3:-}" ]; then
  exec python3 "${ROOT_DIR}/engine/differential-runner/runner.py" \
    --contracts-dir "$1" --target-url "$2" --output "$3"
else
  exec python3 "${ROOT_DIR}/engine/differential-runner/runner.py" \
    --contracts-dir "$1" --target-url "$2"
fi
