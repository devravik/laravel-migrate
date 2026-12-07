#!/usr/bin/env bash
set -euo pipefail

# Locate the laravel-migrate repository root containing engine/ and scripts/.
# Useful when skills are installed standalone via `npx skills add`.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
CANDIDATES=(
  "${LARAVEL_MIGRATE_ROOT:-}"
  "$(cd "${SCRIPT_DIR}/.." 2>/dev/null && pwd || true)"
  "${PWD}"
  "${HOME}/.local/share/laravel-migrate"
  "${HOME}/.gemini/config/plugins/laravel-migrate"
  "${HOME}/.hermes/plugins/laravel-migrate/.."
)

for dir in "${CANDIDATES[@]}"; do
  if [ -n "${dir}" ] && [ -d "${dir}/engine" ] && [ -d "${dir}/scripts" ]; then
    echo "${dir}"
    exit 0
  fi
done

echo "laravel-migrate engine not found locally. Clone https://github.com/devravik/laravel-migrate.git into ~/.local/share/laravel-migrate or set LARAVEL_MIGRATE_ROOT." >&2
exit 1
