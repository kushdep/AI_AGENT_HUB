#!/usr/bin/env bash
# Login roles with passwords from Compose secrets (LLD 92 section 4.2). Schemas, grants and RLS are Alembic.
set -euo pipefail

read_secret() { tr -d '\n' < "/run/secrets/$1"; }

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v app_pw="$(read_secret pg_app_password)" \
  -v platform_pw="$(read_secret pg_platform_password)" \
  -v lg_pw="$(read_secret pg_lg_password)" \
  -v executor_pw="$(read_secret pg_executor_password)" <<'SQL'
CREATE ROLE hub_app LOGIN PASSWORD :'app_pw';
CREATE ROLE hub_platform LOGIN BYPASSRLS PASSWORD :'platform_pw';
CREATE ROLE hub_lg LOGIN PASSWORD :'lg_pw';
CREATE ROLE hub_executor LOGIN PASSWORD :'executor_pw' IN ROLE hub_app;
CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS vector;
SQL
