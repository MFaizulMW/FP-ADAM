# Agen Follow-up (tim C)

Agen menerima webhook alert Grafana, mengambil snapshot diagnosis, melakukan aksi aman, lalu membuat resume report.

## Yang sudah disediakan pilar Simulasi

- **Koneksi:** `postgresql://<user>@db:5432/siakad`. Untuk aksi cancel/terminate, buat role khusus, misalnya:
  ```sql
  CREATE ROLE agent LOGIN PASSWORD '...';
  GRANT pg_monitor, pg_signal_backend TO agent;
  ```
- **Identitas sesi** (`pg_stat_activity.application_name`) untuk whitelist/blacklist aksi:

  | application_name | Asal | Skenario |
  |---|---|---|
  | `siakad-api` | pool aplikasi normal | semua |
  | `siakad-api-leaky` | koneksi bocor (idle in transaction) | 3 |
  | `siakad-job-rekonsiliasi-N` | job transaksi panjang | 5 |
  | `siakad-tukar-kelas-N` | worker tukar kelas | 6 |
  | `siakad-job-update-nilai` | job UPDATE massal | 7 |
  | `siakad-chaos-admin`, `siakad-panel-status` | kontrol & panel — **jangan diganggu** | – |

- **Konteks skenario aktif:** `GET app:8000/admin/scenarios` (header `X-Admin-Token`) atau tabel `chaos_scenario`
  / `chaos_event` — berguna untuk memvalidasi diagnosis agen saat demo.
- **Log PostgreSQL** (deadlock, auto_explain, lock wait) ada di `$PGDATA/log/*.json`; bisa dibaca lewat
  `pg_ls_logdir()` + `pg_read_file()` (butuh `pg_read_server_files`) atau dengan me-mount volume `pgdata` read-only.
