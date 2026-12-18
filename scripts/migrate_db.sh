#!/usr/bin/env bash
# Copies Vettly's one table (user_docs) from the old Postgres to the new one. Docker must be running.
# Fill OLD_DATABASE_URL and DATABASE_URL in .env.migrate (gitignored), then: bash scripts/migrate_db.sh
# The old database is only read. It stops if the new one already has user_docs. No URL is ever printed.
set -euo pipefail
cd "$(dirname "$0")/.."

value() { # read as text, not sourced: the & in a Postgres URL means something to the shell
  sed -n "s/^[[:space:]]*$1[[:space:]]*=[[:space:]]*//p" .env.migrate | tail -n 1 | tr -d '\r' | sed -E "s/[[:space:]]+\$//; s/^[\"'](.*)[\"']\$/\1/"
}
[ -f .env.migrate ] || { echo "No .env.migrate file"; exit 1; }
for name in OLD_DATABASE_URL DATABASE_URL; do
  url=$(value "$name")
  case "$url" in
    postgres://*|postgresql://*) ;;
    *) echo "$name in .env.migrate is empty or does not start with postgresql://"; exit 1 ;;
  esac
  export "$name=${url/-pooler./.}" # pg_dump needs Neon's direct host, not the pooled one
done
# the part after the last @ is the host and database name
[ "${OLD_DATABASE_URL##*@}" != "${DATABASE_URL##*@}" ] || { echo "Both names point to the same database"; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker is not running. Start Docker Desktop and try again"; exit 1; }

# -e NAME passes the value on without putting it in a command line here
docker run --rm -i -e OLD_DATABASE_URL -e DATABASE_URL postgres:18-alpine bash -s <<'IN'
set -euo pipefail
ask() { psql -X -q -At -v ON_ERROR_STOP=1 "$1" -c "$2" </dev/null; }
tables="select coalesce(string_agg(schemaname || '.' || tablename, ', ' order by schemaname, tablename), 'none')
  from pg_tables where schemaname not in ('pg_catalog', 'information_schema')"
# row count plus one fingerprint of every row
sums="select count(*) || ' rows, ' || coalesce(md5(string_agg(md5(d::text), '' order by user_id collate \"C\", kind collate \"C\")), '-') from public.user_docs d"

# set first, then used: a failed connection stops the script here
found=$(ask "$OLD_DATABASE_URL" "$tables") || { echo "STOPPED: could not read the old database"; exit 1; }
empty=$(ask "$DATABASE_URL" "select to_regclass('public.user_docs') is null") || { echo "STOPPED: could not read the new database"; exit 1; }
echo "Tables in the old database: $found"
if [ "$empty" != t ]; then
  echo "STOPPED: the new database already has user_docs. Nothing was changed."
  exit 1
fi

before=$(ask "$OLD_DATABASE_URL" "$sums")
pg_dump --format=custom --no-owner --no-privileges --table=public.user_docs "$OLD_DATABASE_URL" </dev/null |
  pg_restore --no-owner --no-privileges --single-transaction --exit-on-error --dbname="$DATABASE_URL"
after=$(ask "$DATABASE_URL" "$sums")

echo "Old: ${before%%,*}. New: ${after%%,*}."
[ "$before" = "$after" ] || { echo "FAILED: the two copies differ"; exit 1; }
echo "OK: every row matches"
IN
