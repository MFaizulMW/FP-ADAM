#!/bin/bash
# Dijalankan SEKALI oleh image postgres ketika volume data masih kosong.
# Membuat role aplikasi & monitoring serta ekstensi yang dibutuhkan.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v app_password="${APP_DB_PASSWORD:-siakad}" \
  -v monitor_password="${MONITOR_DB_PASSWORD:-monitor}" <<'EOSQL'
-- Role pemilik skema & yang dipakai aplikasi SIAKAD (bukan superuser,
-- supaya batas max_connections berlaku seperti aplikasi sungguhan).
CREATE ROLE siakad LOGIN PASSWORD :'app_password';
ALTER DATABASE siakad OWNER TO siakad;
ALTER SCHEMA public OWNER TO siakad;
-- Panel skenario perlu melihat pg_stat_activity semua sesi.
GRANT pg_read_all_stats TO siakad;

-- Role read-only untuk postgres_exporter / Grafana (pilar Monitoring).
CREATE ROLE monitor LOGIN PASSWORD :'monitor_password';
GRANT pg_monitor TO monitor;

CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- Supaya tim bisa me-reset statistik sebelum membandingkan before/after.
GRANT EXECUTE ON FUNCTION pg_stat_statements_reset(oid, oid, bigint) TO siakad;
EOSQL
