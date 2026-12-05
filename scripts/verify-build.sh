#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 2 ]; then
  echo "Usage: $0 <target-dir> <go|rust>" >&2
  exit 2
fi

TARGET_DIR="$1"
KIND="$2"

cd "${TARGET_DIR}"

case "${KIND}" in
  go)
    UNFORMATTED="$(gofmt -l .)"
    if [ -n "${UNFORMATTED}" ]; then
      echo "gofmt check failed on:" >&2
      echo "${UNFORMATTED}" >&2
      exit 1
    fi
    go vet ./...
    go test ./...
    ;;
  rust)
    cargo fmt --check
    cargo clippy --all-targets
    cargo test
    ;;
  *)
    echo "Unsupported target kind: ${KIND}" >&2
    exit 2
    ;;
esac

if [ -f package.json ]; then
  if jq -e '.scripts["types:check"]' package.json >/dev/null 2>&1; then
    npm run types:check
  fi
  if jq -e '.scripts["check"]' package.json >/dev/null 2>&1; then
    npm run check
  fi
  if jq -e '.scripts["build"]' package.json >/dev/null 2>&1; then
    npm run build
  fi
fi
