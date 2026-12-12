# FP-ADAM — Database Performance Monitoring (SIAKAD)

Sebuah perusahaan mengalami penurunan performa aplikasi transaksi: aplikasi lambat dan sebagian request timeout.
Repo ini membangun ekosistem untuk **memicu, memantau, menguji, dan menindaklanjuti** degradasi performa PostgreSQL,
dengan studi kasus **SIAKAD** (Sistem Informasi Akademik).

| Pilar | Isi | Folder | Status |
|---|---|---|---|
| 1 · Simulasi | PostgreSQL 16 + aplikasi SIAKAD + 7 skenario pemicu + mode perbaikan + panel | `db/`, `app/` | ✅ selesai |
| 2 · Monitoring & Alert | Prometheus, postgres_exporter, Grafana, alert ke Telegram/Discord | `monitoring/` | in progress (stack terpasang, dashboard & alert menyusul) |
| 3 · Testing | Test plan JMeter (baseline & per skenario) | `loadtest/` | tim C |
| 4 · Agen | Agen follow-up otomatis + resume report | `agent/` | tim C |

```
┌──────────────┐  HTTP   ┌──────────────────────────┐  SQL   ┌────────────────────────────┐
│ JMeter /     │ ──────▶ │ app (FastAPI, :8000)     │ ─────▶ │ db (PostgreSQL 16, :5432)  │
│ browser      │         │  /api/*   SIAKAD         │        │  pg_stat_statements        │
└──────────────┘         │  /admin/* pemicu skenario│        │  auto_explain, log lock,   │
                         │  /panel   panel demo     │        │  slow query, temp file     │
                         │  /metrics Prometheus     │        └────────────────────────────┘
                         └──────────────────────────┘
```

## Menjalankan

Prasyarat: Docker Desktop (RAM ≥ 4 GB untuk Docker).

```bash
cp .env.example .env            # opsional, semua nilai punya default
docker compose up -d --build --wait
```

Start pertama menjalankan seed (±1,5–3 menit: 50 rb mahasiswa, ±2,1 juta KRS, ±1,9 juta nilai).
App baru start setelah seed selesai. Pantau dengan `docker compose logs -f db`.

| URL | Isi |
|---|---|
| http://localhost:8000/panel | Panel skenario: tombol ON / OFF / FIX + kondisi DB live |
| http://localhost:8000/docs | Swagger semua endpoint |
| http://localhost:8000/metrics | Metrik aplikasi (latensi per endpoint, status skenario, pool) |
| `localhost:5432` db `siakad` | user `siakad`/`siakad` (aplikasi), `monitor`/`monitor` (pg_monitor, untuk exporter) |
| http://localhost:9090 | Prometheus (status target: `/targets`) |
| http://localhost:3000 | Grafana, login sesuai `GRAFANA_ADMIN_USER`/`GRAFANA_ADMIN_PASSWORD` di `.env` (default `admin`/`admin` bila `.env` tidak ada) |

**Akun:** semua mahasiswa (username = NIM) dan dosen (username = NIDN) berpassword `password123`.
Contoh: mahasiswa aktif `2023010001`, dosen `0100000001`. Token admin default: `siakad-admin` (header `X-Admin-Token`).

### Seed ulang

```bash
docker compose exec db psql -U siakad -d siakad -f /seed/seed.sql                      # ukuran default
docker compose exec db psql -U siakad -d siakad -v n_mahasiswa=8000 -f /seed/seed.sql  # versi kecil (kelipatan 80)
docker compose restart app                                                              # muat ulang state skenario
```

Reset total (hapus volume): `docker compose down -v && docker compose up -d --build --wait`.

### Log PostgreSQL

`logging_collector` aktif, log ada di `$PGDATA/log` (teks `.log` + JSON `.json`):

```bash
docker compose exec db bash -c 'tail -f $PGDATA/log/postgresql-*.log'
```

Yang tercatat: query > 500 ms, rencana eksekusi query > 1 s (auto_explain), lock wait > 1 s, deadlock,
temp file, autovacuum, checkpoint. Role `monitor` bisa membaca daftar file via `pg_ls_logdir()`.

## API SIAKAD

Login dulu: `POST /api/auth/login {"username": "<NIM/NIDN>", "password": "password123"}` lalu kirim
`Authorization: Bearer <access_token>`.

| Method | Endpoint | Peran | Fungsi |
|---|---|---|---|
| POST | `/api/auth/login` | – | login, dapat token |
| GET | `/api/me` | semua | profil |
| GET | `/api/jadwal` | semua | jadwal periode aktif |
| GET | `/api/kelas?q=` | semua | kelas yang dibuka (filter kode/nama MK) |
| GET | `/api/mahasiswa?q=` | semua | cari mahasiswa (nama/NIM) + IPK |
| GET | `/api/mahasiswa/{nim}/transkrip` | semua | transkrip per NIM |
| GET | `/api/transkrip` | mahasiswa | transkrip sendiri |
| GET/POST | `/api/krs` | mahasiswa | lihat KRS / ambil kelas `{"kelas_id": ..}` |
| DELETE | `/api/krs/{kelas_id}` | mahasiswa | batal kelas |
| POST | `/api/krs/tukar` | mahasiswa | pindah kelas paralel `{"dari_kelas_id", "ke_kelas_id"}` |
| GET | `/api/dosen/kelas` | dosen | kelas yang diampu |
| GET | `/api/dosen/kelas/{id}/peserta` | dosen | peserta + nilai |
| POST | `/api/nilai` | dosen | input nilai `{"krs_id", "nilai_angka"}` |
| GET | `/api/laporan/rekap-ipk?angkatan=` | semua | rekap IPK per prodi & angkatan (berat) |
| GET | `/api/pembayaran` | mahasiswa | tagihan UKT |
| POST | `/api/pembayaran/{id}/bayar` | mahasiswa | bayar via payment gateway (simulasi) |

Kode error yang relevan untuk pengujian: `503 pool_timeout` (antre pool > 10 s), `503 database_unavailable`
(mis. *too many clients*), `504 statement_timeout` (query > 15 s), `409 deadlock`.

## Skenario degradasi

Setiap skenario punya dua saklar: **ON** memicu masalah, **FIX** menerapkan perbaikan sementara pemicu tetap
berjalan, sehingga bisa dibandingkan *before* (ON) vs *after* (ON + FIX). Kontrol lewat panel atau API:

```bash
T="X-Admin-Token: siakad-admin"
curl -X POST localhost:8000/admin/scenario/krs_war/on -H "$T"                                  # ON (param default)
curl -X POST localhost:8000/admin/scenario/krs_war/on -H "$T" -H "Content-Type: application/json" -d '{"hold_ms": 500, "workers": 20}'
curl -X POST localhost:8000/admin/scenario/krs_war/fix/on -H "$T"                              # after
curl -X POST localhost:8000/admin/scenario/krs_war/off -H "$T"                                 # pulihkan
curl -X POST localhost:8000/admin/reset -H "$T"                                                # matikan semua
curl localhost:8000/admin/scenarios -H "$T"                                                    # status + parameter
```

| # | Nama (API) | Pemicu | Gejala di DB | Ambang alert | Perbaikan (FIX) |
|---|---|---|---|---|---|
| 1 | `missing_index` | DROP index nim/nama mahasiswa, `krs.mahasiswa_id`, `nilai.mahasiswa_id` | Seq Scan tabel 2 juta baris, mean_exec_time naik, CPU & disk read naik | rata-rata query > 500 ms selama 1 menit | CREATE INDEX ulang |
| 2 | `krs_war` | Ambil KRS: `SELECT … FOR UPDATE` kuota kelas lalu validasi lambat (`hold_ms`) di dalam lock | banyak sesi `wait_event_type = Lock`, request timeout | sesi menunggu lock > 5 selama 1 menit | UPDATE atomik `WHERE terisi < kuota` setelah validasi |
| 3 | `connection_exhaustion` | Setiap request membuka koneksi baru tanpa pool dan tidak menutupnya selama `leak_seconds` | koneksi ≈ max_connections, *too many clients*, idle in transaction menumpuk | koneksi > 80% max_connections | kembali ke pool terbatas, koneksi bocor ditutup |
| 4 | `heavy_report` | Rekap IPK seluruh angkatan dihitung langsung dengan `work_mem` kecil | temp file GB-an, CPU tinggi, endpoint lain ikut lambat | temp_bytes naik / CPU > 85% selama 2 menit | baca dari materialized view `mv_rekap_ipk` |
| 5 | `long_transaction` | Job "rekonsiliasi pembayaran" membuka transaksi, mengunci tagihan BELUM, lalu diam `duration_s`; endpoint bayar memanggil gateway di dalam transaksi | umur transaksi tinggi, pembayaran timeout karena lock, vacuum terhambat | transaksi > 60 s | `idle_in_transaction_session_timeout=30s`; gateway di luar transaksi |
| 6 | `deadlock` | Tukar kelas meng-update 2 baris kelas sesuai urutan request (A→B vs B→A) | counter deadlocks naik, error 40P01 di log | deadlock > 0 dalam 5 menit | kunci baris berurutan id (`ORDER BY id FOR UPDATE`) |
| 7 | `table_bloat` | Autovacuum tabel `nilai` dimatikan, job UPDATE massal per rentang id | n_dead_tup tinggi, tabel membengkak | dead tuple > 20% | autovacuum agresif per tabel + VACUUM (ANALYZE) |

**Beban latar internal.** Skenario 1–4 bisa dipicu oleh JMeter saja, atau diberi `workers > 0` agar aplikasi
membangkitkan bebannya sendiri (berguna untuk demo tanpa JMeter). Skenario 5–7 selalu membawa beban sendiri
(job/worker) dan cukup dinyalakan.

**Data kelas khusus** (periode aktif, hari Sabtu sehingga tidak bentrok):
`MKU901-A` kuota 40 & kosong untuk war KRS; `MKU902-A` dan `MKU902-B` masing-masing berisi 40 mahasiswa untuk tukar kelas.
Kosongkan kembali kelas war dengan `POST /admin/krs-war/reset`.

### Hasil verifikasi (laptop 12 CPU, Docker 8 GB, data default)

| Skenario | OFF (normal) | ON (before) | ON + FIX (after) |
|---|---|---|---|
| 1 · missing_index — 20 user cari/transkrip | avg 75 ms, p95 247 ms | avg 3.813 ms, p95 8.805 ms | avg 54 ms, p95 138 ms |
| 2 · krs_war — 150 user ambil kelas yang sama | lock wait maks 1 | lock wait maks 19, 66% request 503 | lock wait maks 6, 0 error |
| 3 · connection_exhaustion — 300 user | 21 koneksi | 97/100 koneksi, 76 idle in tx, 93% request 503 | 21 koneksi, 0 error |
| 4 · heavy_report — 5 laporan + 25 user jadwal | temp +41 MB | temp +1,8 GB, laporan p95 11 s | laporan avg 348 ms |
| 5 · long_transaction | – | transaksi 77 s+, bayar tagihan → 504 | sesi diputus pada 30 s, bayar 3,1 s |
| 6 · deadlock | 0 | +14 deadlock / 10 s | 0 |
| 7 · table_bloat (5 batch) | dead 0%, 264 MB | dead 33%, 401 MB | dead 0% (autovacuum ±15 s), ukuran berhenti tumbuh |

## Bahan untuk tim lain

- **Monitoring (B):** target scrape app `app:8000/metrics`; DB via role `monitor` (pg_monitor). Status skenario
  diekspos sebagai `siakad_scenario_enabled{scenario=..}` dan dicatat di tabel `chaos_event` (cocok untuk anotasi
  Grafana: `SELECT ts AS time, scenario || ' ' || action AS text FROM chaos_event WHERE $__timeFilter(ts)`).
- **Testing (C):** CSV data uji siap pakai di `GET /admin/loadtest-data/{jenis}.csv?limit=N`
  (`mahasiswa`, `dosen`, `war`, `swap_a`, `swap_b`, `pembayaran`, `search`); tautan juga ada di panel.
  Reset statistik sebelum setiap run: `POST /admin/stats/reset`.
- **Agen (C):** sesi yang dibuat simulasi diberi `application_name` jelas (`siakad-api`, `siakad-api-leaky`,
  `siakad-job-rekonsiliasi-*`, `siakad-tukar-kelas-*`, `siakad-job-update-nilai`) sehingga agen bisa
  mengidentifikasi pelaku di `pg_stat_activity` dan menerapkan whitelist.

Detail tambahan di [monitoring/README.md](monitoring/README.md), [loadtest/README.md](loadtest/README.md),
[agent/README.md](agent/README.md), dan ERD di [docs/erd.md](docs/erd.md).

## Struktur repo

```
docker-compose.yml        db (PostgreSQL 16) + app (FastAPI)
db/init/                  role & ekstensi, skema, pemanggil seed (sekali saat volume kosong)
db/seed/seed.sql          generator data (idempoten)
app/siakad/
  services.py             logika bisnis + jalur kode "bermasalah" vs "perbaikan"
  scenarios.py            ScenarioManager: 7 skenario, worker beban latar, status DB
  routers/api.py          endpoint SIAKAD
  routers/admin.py        endpoint chaos & data JMeter
  static/panel.html       panel demo
monitoring/ loadtest/ agent/   pilar 2–4
docs/erd.md               ERD & index
```
