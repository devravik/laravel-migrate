#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
WORKSPACE="${1:-.}"

exec python3 "${ROOT_DIR}/engine/project-discovery/discover.py" --workspace "${WORKSPACE}"
