#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd -P "${SCRIPT_DIR}/.." && pwd -P)"

usage() {
  cat <<'EOF'
Usage: install-agents.sh --agent <agent> [--workspace <dir>] [--dry-run]

Install or link laravel-migrate into any supported agentic coding runtime:
  antigravity   Install via `agy plugin install`
  claude        Install via `claude plugin install` (or print --plugin-dir command)
  gemini        Link extension via `gemini extensions link` (includes BeforeTool hook in gemini-extension.json)
  hermes        Symlink skills into ~/.hermes/skills/laravel-migrate-*
  codex         Symlink skills into ~/.agents/skills/laravel-migrate-* (or <workspace>/.agents/skills)
  cursor        Symlink skills into <workspace>/.agents/skills/laravel-migrate-* (default: ~/.agents/skills)
  opencode      Symlink skills into <workspace>/.agents/skills/laravel-migrate-* (default: ~/.agents/skills)
  universal     Symlink skills into <workspace>/.agents/skills/laravel-migrate-* and copy/link AGENTS.md guidance
EOF
}

AGENT=""
WORKSPACE=""
DRY_RUN=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --agent)
      AGENT="${2:-}"
      shift 2
      ;;
    --workspace)
      WORKSPACE="${2:-}"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown option: $1" >&2
      usage
      exit 2
      ;;
  esac
done

if [ -z "${AGENT}" ]; then
  usage
  exit 2
fi

run_cmd() {
  if [ "${DRY_RUN}" -eq 1 ]; then
    echo "[dry-run] $*"
  else
    "$@"
  fi
}

link_skills_to_dir() {
  local dest_root="$1"
  run_cmd mkdir -p "${dest_root}"
  for skill in audit plan migrate verify; do
    local src="${REPO_ROOT}/skills/${skill}"
    local dst="${dest_root}/laravel-migrate-${skill}"
    if [ "${DRY_RUN}" -eq 1 ]; then
      echo "[dry-run] ln -sfn ${src} ${dst}"
    else
      ln -sfn "${src}" "${dst}"
    fi
  done
  echo "Linked laravel-migrate skills into ${dest_root}"
}

print_safety_hook_note() {
  local runtime_name="$1"
  echo "Safety guard hook wiring (${runtime_name}): configure PreToolUse/pre-command hook to run:"
  echo "  python3 \"${REPO_ROOT}/hooks/scripts/safety-guard.py\" --runtime claude"
  echo "See ${REPO_ROOT}/hooks/hooks.json and ${REPO_ROOT}/rules/AGENTS.md for guard policy details."
}

case "${AGENT}" in
  antigravity)
    if command -v agy >/dev/null 2>&1; then
      run_cmd agy plugin install "${REPO_ROOT}"
    else
      echo "agy CLI not found. Symlink ${REPO_ROOT} into ~/.gemini/config/plugins/laravel-migrate"
      run_cmd mkdir -p "${HOME}/.gemini/config/plugins"
      run_cmd ln -sfn "${REPO_ROOT}" "${HOME}/.gemini/config/plugins/laravel-migrate"
    fi
    ;;
  claude)
    if command -v claude >/dev/null 2>&1; then
      echo "To test directly in Claude Code: claude --plugin-dir ${REPO_ROOT}"
      echo "To install via Claude plugin manager: claude plugin install ${REPO_ROOT}"
    else
      echo "claude CLI not found. Run: claude --plugin-dir ${REPO_ROOT}"
    fi
    ;;
  gemini)
    if command -v gemini >/dev/null 2>&1; then
      run_cmd gemini extensions link "${REPO_ROOT}"
    else
      echo "gemini CLI not found. Run: gemini extensions link ${REPO_ROOT}"
    fi
    echo "Gemini CLI BeforeTool safety guard hook is wired via ${REPO_ROOT}/gemini-extension.json (safety-guard.py --runtime gemini)."
    ;;
  hermes)
    link_skills_to_dir "${HOME}/.hermes/skills"
    run_cmd mkdir -p "${HOME}/.hermes/plugins"
    if [ "${DRY_RUN}" -eq 1 ]; then
      echo "[dry-run] ln -sfn ${REPO_ROOT}/hermes ${HOME}/.hermes/plugins/laravel-migrate"
    else
      ln -sfn "${REPO_ROOT}/hermes" "${HOME}/.hermes/plugins/laravel-migrate"
    fi
    ;;
  universal)
    dest_ws="${WORKSPACE:-${PWD}}"
    link_skills_to_dir "${dest_ws}/.agents/skills"
    if [ -e "${dest_ws}/AGENTS.md" ] && [ ! -L "${dest_ws}/AGENTS.md" ]; then
      run_cmd ln -sfn "${REPO_ROOT}/rules/AGENTS.md" "${dest_ws}/AGENTS.laravel-migrate.md"
    else
      run_cmd ln -sfn "${REPO_ROOT}/rules/AGENTS.md" "${dest_ws}/AGENTS.md"
    fi
    print_safety_hook_note "universal"
    ;;
  codex|cursor|opencode)
    if [ -n "${WORKSPACE}" ]; then
      link_skills_to_dir "${WORKSPACE}/.agents/skills"
    else
      link_skills_to_dir "${HOME}/.agents/skills"
    fi
    print_safety_hook_note "${AGENT}"
    ;;
  *)
    echo "Unsupported agent: ${AGENT}" >&2
    usage
    exit 2
    ;;
esac
