#!/bin/bash
# Seed data awal (hanya saat volume kosong). Untuk seed ulang lihat README.
set -euo pipefail

N="${SEED_N_MAHASISWA:-50000}"
echo ">> Seeding SIAKAD dengan ${N} mahasiswa (bisa beberapa menit)..."
PGOPTIONS="-c role=siakad" psql -v ON_ERROR_STOP=1 \
  --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -v n_mahasiswa="$N" -f /seed/seed.sql
echo ">> Seed selesai."
