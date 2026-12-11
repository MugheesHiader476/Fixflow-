#!/usr/bin/env bash
# Project-local PostgreSQL 18 + pgvector on a Unix socket (port 55432, no TCP listener).
#   init    create the cluster once, the `fixflow` and `fixflow_test` databases with pgvector, and set
#           DATABASE_URL in backend/.env if it is empty. Never touches an existing cluster or value.
#   start | stop | status
# pgvector comes from the system (`sudo apt-get install postgresql-18-pgvector`) when installed; otherwise `init`
# downloads the Ubuntu postgresql-18 and postgresql-18-pgvector packages with `apt-get download` (no sudo) and
# extracts them under .local/postgres/runtime.
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
database_dir="$project_dir/.local/postgres"
runtime_bin="$database_dir/runtime/usr/lib/postgresql/18/bin"
system_bin="$(pg_config --bindir 2>/dev/null || echo /usr/lib/postgresql/18/bin)"
system_share="$(pg_config --sharedir 2>/dev/null || echo /usr/share/postgresql/18)"

choose_runtime() {
  if [[ -x "$runtime_bin/pg_ctl" ]]; then
    return
  fi
  if [[ -x "$system_bin/pg_ctl" && -f "$system_share/extension/vector.control" ]]; then
    runtime_bin="$system_bin"
    return
  fi
  if [[ "${1:-}" != "download" ]]; then
    runtime_bin="$system_bin"
    return
  fi
  command -v apt-get >/dev/null || { echo "Install PostgreSQL 18 with pgvector, or use docker compose up -d --wait db." >&2; exit 1; }
  echo "System pgvector not found; downloading postgresql-18 and postgresql-18-pgvector into .local/postgres/runtime (no sudo)."
  mkdir -p "$database_dir/debs"
  (cd "$database_dir/debs" && apt-get download postgresql-18 postgresql-18-pgvector >/dev/null)
  for package in "$database_dir"/debs/*.deb; do dpkg -x "$package" "$database_dir/runtime"; done
}

initialize() {
  if [[ -f "$database_dir/data/PG_VERSION" ]]; then
    echo "Local cluster already initialized in .local/postgres/data; nothing changed."
    return
  fi
  choose_runtime download
  umask 077
  mkdir -p "$database_dir"
  if [[ ! -s "$database_dir/owner.pw" ]]; then
    python3 -c "import secrets; print(secrets.token_urlsafe(32))" > "$database_dir/owner.pw"
  fi
  "$runtime_bin/initdb" -D "$database_dir/data" -U fixflow --auth=scram-sha-256 \
    --pwfile="$database_dir/owner.pw" -E UTF8 --locale=C.UTF-8 > "$database_dir/initdb.log"
  start_cluster
  export PGPASSWORD
  PGPASSWORD="$(cat "$database_dir/owner.pw")"
  local psql_bin="$runtime_bin/psql"
  [[ -x "$psql_bin" ]] || psql_bin="psql"
  for database in fixflow fixflow_test; do
    "$psql_bin" -h "$database_dir" -p 55432 -U fixflow -d postgres -qc "CREATE DATABASE $database"
    "$psql_bin" -h "$database_dir" -p 55432 -U fixflow -d "$database" -qc "CREATE EXTENSION vector"
  done
  local url="postgresql+asyncpg://fixflow:${PGPASSWORD}@/fixflow?host=${database_dir}&port=55432"
  local env_file="$project_dir/backend/.env"
  if [[ ! -f "$env_file" ]]; then
    cp "$project_dir/backend/.env.example" "$env_file"
    chmod 600 "$env_file"
  fi
  if grep -qE '^DATABASE_URL=.+' "$env_file"; then
    echo "backend/.env already sets DATABASE_URL; left unchanged."
  else
    grep -v '^DATABASE_URL=' "$env_file" > "$env_file.tmp" || true
    printf 'DATABASE_URL=%s\n' "$url" >> "$env_file.tmp"
    mv "$env_file.tmp" "$env_file"
    chmod 600 "$env_file"
    echo "Wrote DATABASE_URL to backend/.env (password in .local/postgres/owner.pw)."
  fi
  echo "Disposable test database for pytest/evals: TEST_DATABASE_URL=${url/\/fixflow\?/\/fixflow_test?}" \
    | sed -E 's#(fixflow:)[^@]+@#\1<owner.pw>@#'
  echo "Next: myenev/bin/alembic upgrade head"
}

start_cluster() {
  if ! "$runtime_bin/pg_ctl" -D "$database_dir/data" status >/dev/null 2>&1; then
    "$runtime_bin/pg_ctl" -D "$database_dir/data" -l "$database_dir/postgres.log" \
      -o "-p 55432 -k $database_dir -c listen_addresses=''" start
  fi
}

command="${1:-status}"
if [[ "$command" == "init" ]]; then
  initialize
  exit 0
fi
choose_runtime
if [[ ! -f "$database_dir/data/PG_VERSION" ]]; then
  echo "Local cluster is not initialized. Run: bash scripts/local_postgres.sh init" >&2
  exit 1
fi
case "$command" in
  start) start_cluster ;;
  stop) "$runtime_bin/pg_ctl" -D "$database_dir/data" -m fast stop ;;
  status) "$runtime_bin/pg_ctl" -D "$database_dir/data" status ;;
  *) echo "Usage: bash scripts/local_postgres.sh {init|start|stop|status}" >&2; exit 2 ;;
esac
