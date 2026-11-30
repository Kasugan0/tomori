#!/usr/bin/env sh
set -eu

# Idempotent PostgreSQL database initialization for Tomori.
# Executed automatically by official postgres entrypoint on fresh volume initialization.

DEV_DB="${TOMORI_PG_DB:-${POSTGRES_DB:-tomori_dev}}"
TEST_DB="${TOMORI_PG_TEST_DB:-tomori_test}"

psql -v ON_ERROR_STOP=1 \
  --username "${POSTGRES_USER:-tomori}" \
  --dbname "${POSTGRES_DB:-postgres}" \
  -v dev_db="${DEV_DB}" \
  -v test_db="${TEST_DB}" <<'EOSQL'
SELECT format('CREATE DATABASE %I', :'dev_db')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'dev_db')\gexec

SELECT format('CREATE DATABASE %I', :'test_db')
WHERE NOT EXISTS (SELECT 1 FROM pg_database WHERE datname = :'test_db')\gexec
EOSQL
