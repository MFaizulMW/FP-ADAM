# Monitoring & Alert (tim B)

Folder untuk konfigurasi Prometheus, postgres_exporter, node_exporter, Grafana (dashboard JSON, alert rule, contact point).
Tambahkan service-nya ke `docker-compose.yml` di root (network default compose sudah bisa menjangkau `db` dan `app`).

## Komponen

| Service | Port host | Fungsi |
|---|---|---|
| `prometheus` | 127.0.0.1:9090 | scrape semua target tiap 10 dtk, simpan TSDB (volume `prometheus-data`) |
| `postgres-exporter` | – | metrik PostgreSQL via role `monitor`, termasuk `pg_stat_statements` (`--collector.stat_statements`) |
| `node-exporter` | – | metrik CPU/RAM/disk host Docker |
| `grafana` | 127.0.0.1:3000 | visualisasi & alerting; datasource diprovisioning dari `grafana/provisioning/` |

Konfigurasi scrape: `prometheus/prometheus.yml`. Setelah mengubahnya:
`curl -X POST localhost:9090/-/reload`.

Dashboard: simpan file JSON di `grafana/dashboards/`; otomatis muncul di folder **SIAKAD**.

### Catatan

- Prometheus (9090) dan Grafana (3000) hanya di-bind ke `127.0.0.1`, jadi hanya bisa diakses dari mesin yang menjalankan compose.
- `GRAFANA_ADMIN_PASSWORD` hanya dibaca saat volume `grafana-data` pertama kali dibuat. Untuk mengganti password setelahnya:
  `docker compose exec grafana grafana cli admin reset-admin-password <password-baru>`
- Collector `stat_statements` hanya mengekspor query teratas (berdasarkan total waktu), jadi rata-rata waktu query
  dari metrik ini adalah rata-rata query terberat, bukan semua query.
- Di Docker Desktop (Windows/Mac), node_exporter membaca **VM Linux milik Docker**, bukan laptop host. Metrik CPU/RAM/disk
  yang tampil adalah sumber daya yang benar-benar tersedia untuk PostgreSQL.

  

## Yang sudah disediakan pilar Simulasi

**Koneksi DB untuk exporter**

```
DATA_SOURCE_NAME=postgresql://monitor:monitor@db:5432/siakad?sslmode=disable
```

Role `monitor` punya `pg_monitor` (baca `pg_stat_activity`, `pg_stat_statements`, `pg_locks`, `pg_ls_logdir()`).

**Metrik aplikasi** — scrape `app:8000/metrics`:

| Metrik | Arti |
|---|---|
| `siakad_http_request_duration_seconds{method,route,status}` | histogram latensi per endpoint (p95, rate error/timeout) |
| `siakad_http_requests_in_flight` | request yang sedang diproses |
| `siakad_scenario_enabled{scenario}` / `siakad_scenario_fixed{scenario}` | skenario sedang ON / mode perbaikan |
| `siakad_pool_size`, `siakad_pool_available`, `siakad_pool_requests_waiting`, `siakad_pool_max` | kondisi pool koneksi aplikasi |
| `siakad_leaked_connections` | koneksi bocor (skenario 3) |
| `siakad_deadlocks_seen_total` | error deadlock yang diterima aplikasi |
| `siakad_scenario_worker_ops_total{scenario,result}` | aktivitas worker beban latar |

**Anotasi Grafana** (datasource PostgreSQL ke db `siakad`):

```sql
SELECT ts AS time, scenario || ' ' || action AS text, scenario AS tags
FROM chaos_event WHERE $__timeFilter(ts) ORDER BY ts
```

## Query acuan per alert (sesuai matriks skenario)

| Alert | Query SQL acuan |
|---|---|
| Rata-rata query > 500 ms | `SELECT sum(total_exec_time)/nullif(sum(calls),0) FROM pg_stat_statements` (hitung delta per interval) |
| Koneksi > 80% max | `SELECT count(*) * 100.0 / current_setting('max_connections')::int FROM pg_stat_activity WHERE backend_type='client backend'` |
| Sesi menunggu lock > 5 | `SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'` |
| Transaksi > 60 s | `SELECT max(extract(epoch FROM now() - xact_start)) FROM pg_stat_activity WHERE xact_start IS NOT NULL` |
| Deadlock > 0 / 5 menit | `SELECT deadlocks FROM pg_stat_database WHERE datname = 'siakad'` (pakai `increase()`) |
| Temp file | `SELECT temp_bytes FROM pg_stat_database WHERE datname = 'siakad'` |
| Dead tuple > 20% | `SELECT relname, n_dead_tup * 100.0 / nullif(n_live_tup + n_dead_tup, 0) FROM pg_stat_user_tables` |
| Cache hit < 95% | `SELECT blks_hit * 100.0 / nullif(blks_hit + blks_read, 0) FROM pg_stat_database WHERE datname = 'siakad'` |
