#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 3 ]; then
  echo "Usage: $0 <sqlite|pgsql|mysql|pgsql-json|mysql-json> <target_or_dsn> <output_file>" >&2
  exit 2
fi

DRIVER="$1"
SOURCE="$2"
OUTPUT="$3"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"

mkdir -p "$(dirname "${OUTPUT}")"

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
    exec pg_dump --schema-only --no-owner --no-privileges "${SOURCE}" > "${OUTPUT}"
    ;;
  mysql)
    command -v mysqldump >/dev/null 2>&1 || { echo "mysqldump not installed" >&2; exit 1; }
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
      if [ -n "${MYSQL_PASS}" ]; then
        export MYSQL_PWD="${MYSQL_PASS}"
      fi
      exec mysqldump --single-transaction --no-data --skip-comments --host="${MYSQL_HOST}" --port="${MYSQL_PORT}" --user="${MYSQL_USER}" "${MYSQL_DB}" > "${OUTPUT}"
    else
      exec mysqldump --single-transaction --no-data --skip-comments "${SOURCE}" > "${OUTPUT}"
    fi
    ;;
  *)
    echo "Unsupported driver: ${DRIVER}" >&2
    exit 2
    ;;
esac
