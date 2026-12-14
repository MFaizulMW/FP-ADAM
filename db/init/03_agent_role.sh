#!/bin/bash
# Role untuk agen follow-up (pilar 4). Idempoten: aman dijalankan berulang.
#  - volume BARU      : dijalankan otomatis oleh image postgres (setelah 02_seed.sh)
#  - volume SUDAH ADA : jalankan manual sekali:
#      docker compose exec db bash /docker-entrypoint-initdb.d/03_agent_role.sh
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v agent_password="${AGENT_DB_PASSWORD:-agent}" <<'EOSQL'
-- buat role bila belum ada, lalu selalu sinkronkan password
SELECT format('CREATE ROLE agent LOGIN PASSWORD %L', :'agent_password')
WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'agent') \gexec
ALTER ROLE agent PASSWORD :'agent_password';

GRANT pg_monitor TO agent;                    -- baca pg_stat_activity, pg_stat_statements, pg_locks
GRANT pg_signal_backend TO agent;             -- pg_cancel_backend / pg_terminate_backend (tahap follow-up)
GRANT pg_use_reserved_connections TO agent;   -- tetap bisa konek saat koneksi penuh (skenario 3); butuh reserved_connections > 0
GRANT pg_read_all_data TO agent;              -- EXPLAIN query milik siakad (hanya SELECT; agen tidak menulis data)
EOSQL
echo ">> Role agent siap."
