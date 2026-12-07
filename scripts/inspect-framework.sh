#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <target-dir> <go|rust|custom-kind> [output-dir] [workspace-dir]" >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
TARGET_DIR="$1"
KIND="$2"
OUTPUT_DIR="${3:-}"
WORKSPACE_DIR="${4:-}"

ARGS=(--target "${TARGET_DIR}" --kind "${KIND}")
if [ -n "${OUTPUT_DIR}" ]; then
  ARGS+=(--output "${OUTPUT_DIR}")
fi
if [ -n "${WORKSPACE_DIR}" ]; then
  ARGS+=(--workspace "${WORKSPACE_DIR}")
fi

exec python3 "${ROOT_DIR}/engine/framework-intelligence/discover.py" "${ARGS[@]}"
