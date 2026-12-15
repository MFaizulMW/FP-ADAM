#!/bin/bash
# Role baca saja untuk alat diagnosis LLM (agent/siakad_agent/tools.py). Idempoten.
#  - volume BARU      : dijalankan otomatis oleh image postgres
#  - volume SUDAH ADA : jalankan manual sekali:
#      docker compose exec db bash /docker-entrypoint-initdb.d/04_agent_reader_role.sh
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v reader_password="${AGENT_READER_PASSWORD:-agent_reader}" <<'EOSQL'
SELECT format('CREATE ROLE agent_reader LOGIN PASSWORD %L', :'reader_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'agent_reader') \gexec
ALTER ROLE agent_reader PASSWORD :'reader_password';
ALTER ROLE agent_reader SET default_transaction_read_only = on;

GRANT pg_monitor TO agent_reader;                    -- pg_stat_activity, pg_stat_statements, pg_locks
GRANT pg_use_reserved_connections TO agent_reader;   -- tetap bisa konek saat koneksi penuh
-- SENGAJA tanpa pg_signal_backend (tidak bisa menghentikan sesi) dan tanpa pg_read_all_data.

-- SELECT hanya dipakai untuk EXPLAIN (GENERIC_PLAN); alat tidak mengembalikan isi tabel
GRANT USAGE ON SCHEMA public TO agent_reader;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO agent_reader;
GRANT SELECT ON mv_rekap_ipk TO agent_reader;
-- tabel kontrol simulasi mencatat skenario yang dinyalakan: membacanya sama dengan diberi kunci jawaban
REVOKE ALL ON chaos_scenario, chaos_event FROM agent_reader;
EOSQL
echo ">> Role agent_reader siap."
