#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <target-dir> <go|rust|custom-kind> [workspace-dir] [output-json]" >&2
  exit 2
fi

TARGET_DIR="$1"
KIND="$2"
WORKSPACE="${3:-}"
OUTPUT_JSON="${4:-}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

ARGS=(run-gates --target "${TARGET_DIR}" --kind "${KIND}")
if [ -n "${WORKSPACE}" ]; then
  ARGS+=(--workspace "${WORKSPACE}")
fi
if [ -n "${OUTPUT_JSON}" ]; then
  ARGS+=(--output "${OUTPUT_JSON}")
fi

exec python3 "${ROOT_DIR}/engine/target-adapters/adapter.py" "${ARGS[@]}"
