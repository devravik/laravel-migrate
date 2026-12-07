#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

if [ "$#" -eq 0 ]; then
  exec python3 "${ROOT_DIR}/engine/project-discovery/discover.py" --workspace "."
elif [[ "${1:-}" == -* ]]; then
  exec python3 "${ROOT_DIR}/engine/project-discovery/discover.py" "$@"
else
  WORKSPACE="$1"
  shift
  exec python3 "${ROOT_DIR}/engine/project-discovery/discover.py" --workspace "${WORKSPACE}" "$@"
fi
