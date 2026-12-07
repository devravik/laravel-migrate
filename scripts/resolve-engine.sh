#!/usr/bin/env bash
set -euo pipefail

# Locate the laravel-migrate repository root containing engine/ and scripts/.
# Useful when skills are installed standalone via `npx skills add`.

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SCRIPT_PARENT="$(cd -P "${SCRIPT_DIR}/.." 2>/dev/null && pwd -P || true)"
HERMES_PARENT=""
if [ -e "${HOME}/.hermes/plugins/laravel-migrate" ]; then
  HERMES_PARENT="$(cd -P "${HOME}/.hermes/plugins/laravel-migrate" 2>/dev/null && cd -P .. && pwd -P || true)"
fi

CANDIDATES=(
  "${LARAVEL_MIGRATE_ROOT:-}"
  "${SCRIPT_PARENT}"
  "${PWD}"
  "${HOME}/.local/share/laravel-migrate"
  "${HOME}/.gemini/config/plugins/laravel-migrate"
  "${HERMES_PARENT}"
)

for dir in "${CANDIDATES[@]}"; do
  if [ -n "${dir}" ] && [ -d "${dir}/engine" ] && [ -d "${dir}/scripts" ]; then
    resolved="$(cd -P "${dir}" 2>/dev/null && pwd -P || true)"
    if [ -n "${resolved}" ] && [ -d "${resolved}/engine" ] && [ -d "${resolved}/scripts" ]; then
      echo "${resolved}"
      exit 0
    fi
  fi
done

echo "laravel-migrate engine not found locally. Clone https://github.com/devravik/laravel-migrate.git into ~/.local/share/laravel-migrate or set LARAVEL_MIGRATE_ROOT." >&2
exit 1
