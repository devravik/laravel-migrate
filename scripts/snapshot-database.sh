#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 3 ]; then
  echo "Usage: $0 <sqlite|pgsql|mysql|pgsql-json|mysql-json> <target_or_dsn> <output_file>" >&2
  exit 2
fi

DRIVER="$1"
SOURCE="$2"
OUTPUT="$3"
SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
ROOT_DIR="$(cd -P "${SCRIPT_DIR}/.." && pwd -P)"
OUT_DIR="$(dirname "${OUTPUT}")"

mkdir -p "${OUT_DIR}"

TMP_OUT=""
MY_CNF=""
cleanup() {
  if [ -n "${TMP_OUT}" ] && [ -e "${TMP_OUT}" ]; then
    rm -f "${TMP_OUT}"
  fi
  if [ -n "${MY_CNF}" ] && [ -e "${MY_CNF}" ]; then
    rm -f "${MY_CNF}"
  fi
}
trap cleanup EXIT

case "${DRIVER}" in
  sqlite)
    exec python3 "${ROOT_DIR}/engine/database-comparator/compare_database.py" \
      snapshot-sqlite --db "${SOURCE}" --output "${OUTPUT}"
    ;;
  pgsql-json)
    exec python3 "${ROOT_DIR}/engine/database-comparator/compare_database.py" \
      snapshot-pgsql --dsn "${SOURCE}" --output "${OUTPUT}"
    ;;
  mysql-json)
    exec python3 "${ROOT_DIR}/engine/database-comparator/compare_database.py" \
      snapshot-mysql --db "${SOURCE}" --output "${OUTPUT}"
    ;;
  pgsql)
    command -v pg_dump >/dev/null 2>&1 || { echo "pg_dump not installed" >&2; exit 1; }
    TMP_OUT="$(mktemp "${OUT_DIR}/.snapshot.XXXXXX")"
    pg_dump --schema-only --no-owner --no-privileges "${SOURCE}" > "${TMP_OUT}"
    mv "${TMP_OUT}" "${OUTPUT}"
    TMP_OUT=""
    ;;
  mysql)
    command -v mysqldump >/dev/null 2>&1 || { echo "mysqldump not installed" >&2; exit 1; }
    TMP_OUT="$(mktemp "${OUT_DIR}/.snapshot.XXXXXX")"
    if [[ "${SOURCE}" == mysql://* ]]; then
      eval "$(python3 -c '
import shlex, sys, urllib.parse
u = urllib.parse.urlparse(sys.argv[1])
print("MYSQL_HOST=" + shlex.quote(u.hostname or "127.0.0.1"))
print("MYSQL_PORT=" + shlex.quote(str(u.port or 3306)))
print("MYSQL_USER=" + shlex.quote(urllib.parse.unquote(u.username or "root")))
print("MYSQL_PASS=" + shlex.quote(urllib.parse.unquote(u.password or "")))
print("MYSQL_DB=" + shlex.quote(u.path.lstrip("/")))
' "${SOURCE}")"
      EXTRA_ARGS=()
      if [ -n "${MYSQL_PASS}" ]; then
        MY_CNF="$(mktemp)"
        chmod 600 "${MY_CNF}"
        python3 -c '
import sys
cnf_path, pwd = sys.argv[1], sys.argv[2]
escaped = pwd.replace("\\", "\\\\").replace("\"", "\\\"")
with open(cnf_path, "w", encoding="utf-8") as fh:
    fh.write("[client]\npassword=\"" + escaped + "\"\n")
' "${MY_CNF}" "${MYSQL_PASS}"
        EXTRA_ARGS+=("--defaults-extra-file=${MY_CNF}")
      fi
      mysqldump "${EXTRA_ARGS[@]}" --single-transaction --no-data --skip-comments \
        --host="${MYSQL_HOST}" --port="${MYSQL_PORT}" --user="${MYSQL_USER}" "${MYSQL_DB}" > "${TMP_OUT}"
    else
      mysqldump --single-transaction --no-data --skip-comments "${SOURCE}" > "${TMP_OUT}"
    fi
    mv "${TMP_OUT}" "${OUTPUT}"
    TMP_OUT=""
    ;;
  *)
    echo "Unsupported driver: ${DRIVER}" >&2
    exit 2
    ;;
esac
