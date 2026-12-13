# Monitoring & Alert (tim B)

Folder untuk konfigurasi Prometheus, postgres_exporter, node_exporter, Grafana (dashboard JSON, alert rule, contact point).
Tambahkan service-nya ke `docker-compose.yml` di root (network default compose sudah bisa menjangkau `db` dan `app`).

## Komponen

| Service | Port host | Fungsi |
|---|---|---|
| `prometheus` | 9090 | scrape semua target tiap 10 dtk, simpan TSDB (volume `prometheus-data`) |
| `postgres-exporter` | – | metrik PostgreSQL via role `monitor` |
| `node-exporter` | – | metrik CPU/RAM/disk host Docker |
| `grafana` | 3000 | visualisasi & alerting; datasource diprovisioning dari `grafana/provisioning/` |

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



## Dashboard

`grafana/dashboards/siakad-db-overview.json` — "SIAKAD · PostgreSQL Overview" (refresh 10 dtk, rentang 30 menit).
Baris teratas berisi angka kunci; di bawahnya:

| Panel | Metrik / query | Garis ambang |
|---|---|---|
| TPS | `rate` `pg_stat_database_xact_{commit,rollback}` | – |
| Koneksi aktif vs max | `pg_stat_activity_count` per `state`, `pg_settings_max_connections` | 80% max |
| Rata-rata latency query | `rate(..seconds_total) / rate(..calls_total)` dari `pg_stat_statements` | 500 ms |
| Lock waits | `pg_lock_waits_{waiting_sessions,root_blockers}` | 5 |
| Top 10 slow query | `pg_top_queries_*` (calls, mean, max, total) | – |
| Cache hit ratio | `blks_hit / (blks_hit + blks_read)` | 95% |
| Deadlock | `increase(pg_stat_database_deadlocks[5m])` | 1 |
| Transaksi | umur tertua dan sesi `idle in transaction` dari `pg_activity_xact_*` | 60 dtk |
| CPU, memori, disk, filesystem | node_exporter | CPU 85% |

Row **Dampak ke pengguna (API)** (metrik aplikasi):

| Panel | Metrik |
|---|---|
| Latency p95 per route, p50 dan p95 | `histogram_quantile` atas `siakad_http_request_duration_seconds_bucket` |
| Error/timeout per status, rasio error | `status` 5xx dan 409 (503 pool/database, 504 statement timeout, 409 deadlock) |
| Throughput, request sedang diproses | `..._seconds_count`, `siakad_http_requests_in_flight` |
| Pool koneksi, koneksi bocor | `siakad_pool_*`, `siakad_leaked_connections` |

## Notifikasi Telegram

Contact point `telegram-siakad` dan notification policy diprovisioning dari `grafana/provisioning/alerting/`.

1. Buat bot lewat @BotFather (`/newbot`), simpan tokennya.
2. Masukkan bot ke grup, kirim `/start@nama_bot`, lalu buka `https://api.telegram.org/bot<TOKEN>/getUpdates`
   dan ambil `chat.id` grup (angka negatif).
3. Isi `TELEGRAM_BOT_TOKEN` dan `TELEGRAM_CHAT_ID` di `.env`, lalu `docker compose up -d grafana`.
4. Pastikan alert pertama masuk ke grup. Tombol Test di Grafana 12.0.2 gagal untuk contact point ini karena tidak memuat template kustom.

## Anotasi skenario dan dashboard per skenario

Kedua dashboard menandai rentang `<skenario> ON` (merah) dan `<skenario> FIX` (hijau) dari metrik
`siakad_scenario_{enabled,fixed}`, tanpa akses tambahan ke database.

`grafana/dashboards/siakad-scenarios.json` — "SIAKAD · Skenario": satu row per skenario (1–7) berisi gejala utama
beserta garis ambang alert dan status ON/FIX.

## Tren slow query

`grafana/dashboards/siakad-slow-query-trend.json` (rentang 7 hari): total waktu eksekusi, rata-rata latency, dan jumlah
panggilan per jendela 24 jam bergulir, serta top query 24 jam terakhir.

Keterbatasan: retensi Prometheus 15 hari; `/admin/stats/reset` memutus counter; hanya query teratas yang diekspor;
riwayat jumlah alert belum ada karena metrik Grafana tidak di-scrape.

## Alert v1

`grafana/provisioning/alerting/rules-v1.yml`, folder SIAKAD, group `siakad-v1`, evaluasi tiap 10 dtk, `for` 1 menit.
Label `severity`, `scenario`, `category` dipakai agen (tim C) untuk memilih diagnosis.

| Alert | Kondisi | severity | scenario | category |
|---|---|---|---|---|
| `QueryLatencyHigh` | rata-rata waktu query > 500 ms | warning | `missing_index` | `slow_query` |
| `LockWaitsHigh` | sesi menunggu lock > 5 | critical | `krs_war` | `lock` |
| `ConnectionsHigh` | koneksi > 80% `max_connections` | critical | `connection_exhaustion` | `connection` |
| `PostgresExporterDown` | `up{job="postgres"}` = 0 | critical | `umum` | `availability` |
| `PostgresUnreachable` | `pg_up` = 0 | critical | `umum` | `availability` |

Alert metrik memakai NoData/Error = OK agar data kosong tidak memicu notifikasi. Dua alert `availability` memakai
`Alerting`, sehingga metrik yang hilang tetap terdeteksi.

## Alert v2

`grafana/provisioning/alerting/rules-v2.yml`, group `siakad-v2`, label sama seperti v1.

| Alert | Kondisi | for | category |
|---|---|---|---|
| `LongTransaction` | umur transaksi tertua > 60 dtk | 10s | `transaction` |
| `DeadlockDetected` | deadlock bertambah dalam 5 menit | 0s | `deadlock` |
| `TempFilesHigh` | temp file > 100 MB dalam 2 menit | 0s | `temp_file` |
| `CpuHigh` | CPU host > 85% | 2m | `resource` |
| `DeadTupleRatioHigh` | dead tuple > 20% (tabel > 10.000 baris) | 1m | `bloat` |
| `CacheHitLow` | cache hit ratio < 95% | 5m | `cache` |

Skenario → alert:

| # | Skenario | Alert |
|---|---|---|
| 1 | `missing_index` | `QueryLatencyHigh` |
| 2 | `krs_war` | `LockWaitsHigh` |
| 3 | `connection_exhaustion` | `ConnectionsHigh` |
| 4 | `heavy_report` | `TempFilesHigh`, `CpuHigh` |
| 5 | `long_transaction` | `LongTransaction` |
| 6 | `deadlock` | `DeadlockDetected` |
| 7 | `table_bloat` | `DeadTupleRatioHigh` |

## Integrasi agen (tim C)

Semua alert, termasuk status resolved, dikirim ke Telegram **dan** ke agen.

**Kontrak:** `POST http://agent:8080/webhook` di network compose, body JSON bawaan webhook Grafana, tanpa auth.
Nama service harus `agent` dan harus membalas 2xx.

| Field | Isi |
|---|---|
| `status` | `firing` atau `resolved` |
| `receiver`, `groupLabels`, `commonLabels`, `commonAnnotations`, `title`, `message` | ringkasan per grup |
| `alerts[].status`, `.startsAt`, `.endsAt`, `.fingerprint`, `.values`, `.generatorURL` | detail per alert |
| `alerts[].labels` | `alertname`, `severity`, `scenario`, `category` |
| `alerts[].annotations` | `summary`, `description` |

Grup dibentuk per `alertname` dan `scenario`; alert yang masih aktif dikirim ulang tiap 1 jam (pakai `fingerprint`
untuk deduplikasi). Selama service `agent` belum ada, log Grafana mencatat gagal kirim ke webhook.

Contoh payload nyata (dipangkas; `values.A` = nilai terukur, `values.C` = 1 bila melewati ambang):

```json
{
  "receiver": "agent-webhook",
  "status": "firing",
  "alerts": [
    {
      "status": "firing",
      "labels": {
        "alertname": "LockWaitsHigh",
        "category": "lock",
        "grafana_folder": "SIAKAD",
        "instance": "siakad-db",
        "job": "postgres",
        "scenario": "krs_war",
        "server": "db:5432",
        "severity": "critical"
      },
      "annotations": {
        "description": "19 sesi antre lock selama 1 menit. Cari pemegang lock (root blocker).",
        "summary": "19 sesi menunggu lock (ambang 5)"
      },
      "startsAt": "2026-12-13T05:42:50Z",
      "endsAt": "0001-01-01T00:00:00Z",
      "fingerprint": "ce0f70ba77619edd",
      "values": {
        "A": 19,
        "C": 1
      },
      "generatorURL": "http://localhost:3000/alerting/grafana/siakad-lockwaitshigh/view?orgId=1"
    }
  ],
  "groupLabels": {
    "alertname": "LockWaitsHigh",
    "scenario": "krs_war"
  },
  "title": "[FIRING:1] LockWaitsHigh krs_war (lock SIAKAD siakad-db postgres db:5432 critical)"
}
```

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


## Metrik custom (postgres-exporter)

Didefinisikan di `postgres-exporter/queries.yaml` (`--extend.query-path`). Setelah mengubah file:
`docker compose restart postgres-exporter`, lalu pastikan `pg_exporter_user_queries_load_error == 0`.

| Metrik | Label | Arti | Skenario / alert |
|---|---|---|---|
| `pg_lock_waits_waiting_sessions` | – | sesi yang antre lock | 2 · lock > 5 |
| `pg_lock_waits_max_wait_seconds` | – | antrean lock terlama | 2 |
| `pg_lock_waits_root_blockers` | – | pemegang lock yang tidak ikut antre | 2 · bahan agen |
| `pg_activity_xact_sessions` | `application_name`, `state` | jumlah sesi | 3 · idle in transaction |
| `pg_activity_xact_max_xact_age_seconds` | `application_name`, `state` | umur transaksi tertua | 5 · transaksi > 60 dtk |
| `pg_activity_xact_max_state_age_seconds` | `application_name`, `state` | lama di state saat ini | 3, 5 |
| `pg_top_queries_{calls,exec_seconds,rows}` (counter) | `queryid`, `username`, `query` | statistik 10 query terberat | 1, 4 · top slow query |
| `pg_top_queries_{mean,max}_exec_seconds` | `queryid`, `username`, `query` | rata-rata/maks sejak reset | 1, 4 |

Catatan:
- `--extend.query-path` berstatus deprecated (muncul warning di log) tetapi masih berfungsi di v0.17.1.
  Alternatif jangka panjang: `sql_exporter`.
- Sesi milik role `monitor` (exporter sendiri) dikecualikan dari semua metrik custom.
- Saat koneksi DB habis (skenario 3 penuh), exporter juga bisa gagal konek sehingga metrik kosong; pantau `pg_up`.
