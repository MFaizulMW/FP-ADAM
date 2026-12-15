# FP-ADAM — Database Performance Monitoring (SIAKAD)

Sebuah aplikasi transaksi mulai lambat dan sebagian request timeout. Repo ini membangun ekosistem untuk
**memicu, memantau, menguji, dan menindaklanjuti** degradasi performa PostgreSQL, dengan studi kasus
**SIAKAD** (Sistem Informasi Akademik): 50 ribu mahasiswa, ±2,1 juta baris KRS, dan ±1,9 juta baris nilai.

| Pilar | Isi | Folder |
|---|---|---|
| Simulasi | PostgreSQL 16 + aplikasi SIAKAD + 7 skenario degradasi dengan saklar ON / FIX / OFF | `db/`, `app/` |
| Monitoring & alert | Prometheus, exporter, 3 dashboard Grafana, 11 alert rule, notifikasi Telegram | `monitoring/` |
| Load test | Test plan JMeter (baseline + skenario) dan runner before/after | `loadtest/` |
| Agen | Penerima alert yang mendiagnosis, mengambil tindakan aman, dan mengirim resume report | `agent/` |

## Arsitektur

```
                ┌────────────────────┐
  JMeter ──────▶│ app  :8000         │  SQL  ┌──────────────────────────┐
  browser ─────▶│ FastAPI SIAKAD     │──────▶│ db  :5432                │
                │ /api    SIAKAD     │       │ PostgreSQL 16            │
                │ /admin  skenario   │       │ pg_stat_statements,      │
                │ /panel  panel demo │       │ auto_explain, log lock / │
                │ /metrics           │       │ slow query / temp file   │
                └─────────┬──────────┘       └──┬─────────────▲─────────┘
                          │ scrape              │ pg_monitor  │ snapshot, EXPLAIN,
                          │      ┌──────────────▼────┐        │ cancel/terminate
                          │      │ postgres-exporter │        │
                          │      └──────────────┬────┘        │
                          │   node-exporter ──┐ │             │
                          ▼                   ▼ ▼             │
                ┌──────────────────────────────────┐          │
                │ prometheus :9090                 │          │
                └────────────────┬─────────────────┘          │
                                 ▼                            │
                ┌──────────────────────────────────┐ webhook  ┌┴─────────────────────────┐
                │ grafana :3000                    │─────────▶│ agent :8080              │
                │ dashboard + 11 alert rule        │          │ diagnosis, tindakan aman,│
                └────────────────┬─────────────────┘          │ resume report            │
                                 │ alert                      └────────────┬─────────────┘
                                 ▼                                         │ resume 🔴 / ✅
                          ┌─────────────────────────────────────────────┐  │
                          │              grup Telegram                  │◀─┘
                          └─────────────────────────────────────────────┘
```

### Alur satu insiden

1. Skenario dinyalakan dari panel, API admin, atau JMeter. Aplikasi menjalankan jalur kode yang "bermasalah".
2. Gejalanya muncul di PostgreSQL: query lambat, antrean lock, koneksi habis, temp file, transaksi lama, deadlock, atau bloat.
3. `postgres-exporter`, `node-exporter`, dan `/metrics` aplikasi di-scrape Prometheus setiap 10 detik.
4. Grafana mengevaluasi alert rule setiap 10 detik. Kalau ambangnya terlewati selama durasi `for`, alert dikirim
   ke **dua tujuan**: grup Telegram (pemberitahuan singkat) dan webhook agen.
5. Agen membuka insiden, mengambil snapshot database (`pg_stat_activity`, lock, `pg_stat_statements`, EXPLAIN, statistik tabel),
   lalu menentukan akar masalah.
6. Agen merencanakan atau menjalankan tindakan aman sesuai policy, misalnya memutus sesi bocor. Bawaannya dry-run.
7. Agen mengirim **🔴 RESUME INSIDEN** ke grup yang sama: akar masalah, bukti, tindakan, rekomendasi.
8. Setelah FIX diterapkan dan alert pulih, agen mengirim **✅ PULIH** dengan perbandingan kondisi sebelum dan sesudah.

### Komponen (docker compose)

| Service | Teknologi | Port | Peran |
|---|---|---|---|
| `db` | PostgreSQL 16 | 5432 | database SIAKAD dengan observability aktif (`pg_stat_statements`, `auto_explain`, log lock/slow query/temp file/autovacuum, `track_io_timing`) |
| `app` | Python FastAPI + psycopg pool | 8000 | aplikasi SIAKAD, pengendali 7 skenario, panel demo, metrik Prometheus |
| `postgres-exporter` | prometheus-community postgres_exporter | – | metrik PostgreSQL + query kustom (lock wait, umur transaksi, dead tuple) |
| `node-exporter` | Prometheus node_exporter | – | CPU, memori, disk host Docker |
| `prometheus` | Prometheus 3 | 127.0.0.1:9090 | penyimpanan time series |
| `grafana` | Grafana 12 | 127.0.0.1:3000 | dashboard, alert rule, contact point Telegram dan webhook agen |
| `agent` | Python FastAPI + Claude API | 127.0.0.1:8080 | penerima alert: diagnosis oleh LLM, tindakan dibatasi policy, resume report |

Setiap komponen login ke database dengan role sendiri: `siakad` untuk aplikasi, `monitor` (pg_monitor) untuk exporter,
dan `agent` (pg_monitor + pg_signal_backend) untuk agen.

## Struktur folder

```
.
├── docker-compose.yml          semua service, volume, dan konfigurasi PostgreSQL
├── .env.example                contoh konfigurasi (password, token admin, bot Telegram, dry-run agen)
├── db/
│   ├── init/                   dijalankan sekali saat volume database kosong
│   │   ├── 00_roles.sh         role siakad & monitor, ekstensi
│   │   ├── 01_schema.sql       skema SIAKAD + index
│   │   ├── 02_seed.sh          pemanggil seed
│   │   └── 03_agent_role.sh    role agent (dapat dijalankan ulang)
│   │   └── 04_agent_reader_role.sh  role baca saja untuk alat LLM
│   └── seed/seed.sql           generator data uji (idempoten)
├── app/                        aplikasi SIAKAD
│   └── siakad/
│       ├── main.py             FastAPI, lifespan pool & skenario
│       ├── services.py         logika bisnis: jalur "bermasalah" vs jalur "perbaikan"
│       ├── scenarios.py        ScenarioManager: 7 skenario, worker beban latar, status DB
│       ├── routers/api.py      endpoint SIAKAD (/api)
│       ├── routers/admin.py    saklar skenario, reset, data uji JMeter (/admin)
│       ├── routers/monitor.py  jembatan status alert Grafana & insiden agen untuk halaman /uji
│       ├── metrics.py          metrik Prometheus aplikasi
│       └── static/            panel.html (panel skenario), uji.html (uji interaktif)
├── monitoring/
│   ├── prometheus/             konfigurasi scrape
│   ├── postgres-exporter/      queries.yaml (metrik kustom)
│   └── grafana/
│       ├── dashboards/         siakad-db-overview, siakad-scenarios, siakad-slow-query-trend
│       └── provisioning/       datasource, dashboard, alerting (rules, contact point, policy, template pesan)
├── loadtest/
│   ├── jmeter/                 01_baseline, 02_s1_missing_index, 03_s2_krs_war, 04_s3_connection_exhaustion
│   ├── run.py                  runner JMeter: unduh data uji, run before/after, ringkasan
│   └── tools/gen_jmx.py        generator file .jmx
├── agent/
│   ├── siakad_agent/
│   │   ├── main.py             endpoint /webhook, /incidents, /health
│   │   ├── alerts.py           parsing payload Grafana
│   │   ├── processor.py        alur insiden: dedupe → snapshot → diagnosis → tindakan → resume
│   │   ├── llm.py              diagnosis insiden oleh Claude (loop alat)
│   │   ├── snapshot.py         pengambilan kondisi database
│   │   ├── tools.py            alat baca database untuk LLM
│   │   ├── policy.py, actions.py   whitelist tindakan & eksekusi dengan verifikasi ulang
│   │   ├── report.py, notify.py    resume report (Telegram + Markdown)
│   │   └── store.py            penyimpanan insiden (volume agent-data)
│   ├── samples/                contoh payload alert Grafana
│   └── tests/                  tes unit & integrasi
├── scripts/uji_skenario.py     menjalankan 7 skenario berurutan sampai pulih + tabel hasil
└── docs/
    ├── erd.md                  ERD & index
    └── DEMO.md                 panduan demo & uji per skenario
```

## Menjalankan

Prasyarat: Docker Desktop (RAM ≥ 4 GB untuk Docker). Untuk load test: Java 17+ dan Apache JMeter 5.6.

```bash
cp .env.example .env                      # isi token & chat ID bot Telegram, password Grafana
docker compose up -d --build --wait
```

Start pertama menjalankan seed (±3–6 menit). Aplikasi baru start setelah seed selesai (`docker compose logs -f db`).
Volume database yang dibuat sebelum role agen ada perlu menjalankan sekali:
`docker compose exec db bash /docker-entrypoint-initdb.d/03_agent_role.sh` dan `.../04_agent_reader_role.sh`.

| Alamat | Isi |
|---|---|
| http://localhost:8000/uji | **uji skenario interaktif**: satu klik menjalankan ON → alert → resume agen → FIX → pulih, dengan status alert & insiden live |
| http://localhost:8000/panel | panel skenario: tombol ON / FIX / OFF + kondisi DB live |
| http://localhost:8000/docs | Swagger aplikasi |
| http://localhost:3000 | Grafana (`GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD` dari `.env`) |
| http://localhost:9090/targets | Prometheus |
| http://localhost:8080/docs | agen: `/health`, `/incidents`, `/incidents/<id>/report`, `/debug/telegram-test` |

**Akun SIAKAD:** mahasiswa (username = NIM) dan dosen (username = NIDN) berpassword `password123`,
misalnya `2023010001` dan `0100000001`. Token admin: `ADMIN_TOKEN` (default `siakad-admin`, header `X-Admin-Token`).

### Konfigurasi penting (`.env`)

| Variabel | Fungsi |
|---|---|
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | bot & grup Telegram, dipakai Grafana dan agen |
| `AGENT_DRY_RUN` | `true` = agen hanya merencanakan tindakan; `false` = benar-benar cancel/terminate sesi yang diizinkan policy |
| `AGENT_REPORT_TELEGRAM` | `false` = resume report hanya disimpan sebagai Markdown |
| `GRAFANA_ADMIN_PASSWORD` | password admin Grafana (hanya berlaku saat volume Grafana pertama kali dibuat) |
| `SEED_N_MAHASISWA` | ukuran data seed (kelipatan 80) |
| `POOL_MIN`, `POOL_MAX`, `STATEMENT_TIMEOUT_MS` | pool koneksi dan batas waktu query aplikasi |

## Skenario degradasi

Setiap skenario punya dua saklar. **ON** memicu masalah. **FIX** menerapkan perbaikan sementara pemicu tetap berjalan,
sehingga *before* (ON) dan *after* (ON + FIX) bisa dibandingkan.

| # | Nama (API) | Pemicu | Gejala di DB | Alert Grafana | Perbaikan (FIX) |
|---|---|---|---|---|---|
| 1 | `missing_index` | DROP index nim/nama mahasiswa, `krs.mahasiswa_id`, `nilai.mahasiswa_id` | Seq Scan tabel 2 juta baris, waktu query naik | **QueryLatencyHigh**: rata-rata query > 500 ms, 1 mnt | CREATE INDEX ulang |
| 2 | `krs_war` | ambil KRS: `SELECT … FOR UPDATE` kuota lalu validasi lambat di dalam lock | banyak sesi menunggu lock, request timeout | **LockWaitsHigh**: > 5 sesi menunggu lock, 1 mnt | UPDATE atomik `WHERE terisi < kuota` setelah validasi |
| 3 | `connection_exhaustion` | tiap request membuka koneksi baru tanpa pool dan tidak menutupnya | koneksi ≈ max_connections, *too many clients* | **ConnectionsHigh**: koneksi > 80%, 1 mnt | kembali ke pool terbatas, koneksi bocor ditutup |
| 4 | `heavy_report` | rekap IPK seluruh angkatan dihitung langsung dengan `work_mem` kecil | temp file GB-an, CPU tinggi | **TempFilesHigh**: temp > 100 MB / 2 mnt (+ **CpuHigh** > 85%) | materialized view `mv_rekap_ipk` + `work_mem` 8MB |
| 5 | `long_transaction` | job rekonsiliasi membuka transaksi lalu diam; gateway dipanggil di dalam transaksi | umur transaksi tinggi, lock tertahan, vacuum terhambat | **LongTransaction**: transaksi > 60 s | `idle_in_transaction_session_timeout=30s`; gateway di luar transaksi |
| 6 | `deadlock` | tukar kelas meng-update 2 baris dengan urutan berlawanan (A→B vs B→A) | counter deadlock naik, error 40P01 | **DeadlockDetected**: deadlock > 0 dalam 5 mnt | kunci baris berurutan id (`ORDER BY id FOR UPDATE`) |
| 7 | `table_bloat` | autovacuum tabel `nilai` dimatikan, job UPDATE massal | dead tuple tinggi, tabel membengkak | **DeadTupleRatioHigh**: dead tuple > 20%, 1 mnt | autovacuum agresif per tabel + VACUUM (ANALYZE) |

Alert umum lainnya: **PostgresExporterDown**, **PostgresUnreachable**, **CacheHitLow**.

```bash
T="X-Admin-Token: siakad-admin"
curl -X POST localhost:8000/admin/scenario/krs_war/on -H "$T" -H "Content-Type: application/json" -d '{"workers": 30}'
curl -X POST localhost:8000/admin/scenario/krs_war/fix/on -H "$T"     # after
curl -X POST localhost:8000/admin/scenario/krs_war/off -H "$T"        # pulihkan
curl -X POST localhost:8000/admin/reset -H "$T"                       # matikan semua
```

Skenario 1–4 dibebani oleh JMeter atau oleh worker internal (`workers > 0`). Skenario 5–7 membawa bebannya sendiri.

## Pengujian

```bash
python scripts/uji_skenario.py              # 7 skenario berurutan: ON → alert → FIX → pulih → OFF, lalu tabel hasil
python scripts/uji_skenario.py --skenario 1,3

cd loadtest && python run.py fetch-data     # load test JMeter
python run.py run baseline
python run.py run s1 --mode before && python run.py run s1 --mode after

cd agent && pytest -q                       # tes agen
```

### Hasil verifikasi (laptop 12 CPU, Docker 8 GB, data default)

| Skenario | OFF (normal) | ON (before) | ON + FIX (after) |
|---|---|---|---|
| 1 · missing_index — 20 user cari/transkrip | avg 75 ms, p95 247 ms | avg 3.813 ms, p95 8.805 ms | avg 54 ms, p95 138 ms |
| 2 · krs_war — 150 user ambil kelas yang sama | lock wait maks 1 | lock wait maks 19, 66% request 503 | lock wait maks 6, 0 error |
| 3 · connection_exhaustion — 300 user | 21 koneksi | 97/100 koneksi, 76 idle in tx, 93% request 503 | 21 koneksi, 0 error |
| 4 · heavy_report — 5 laporan + 25 user jadwal | temp +41 MB | temp +1,8 GB, laporan p95 11 s | laporan tanpa temp file, ±0,2 s |
| 5 · long_transaction | – | transaksi 77 s+, bayar tagihan → 504 | sesi diputus pada 30 s, bayar 3,1 s |
| 6 · deadlock | 0 | +14 deadlock / 10 s | 0 |
| 7 · table_bloat (5 batch) | dead 0%, 264 MB | dead 33%, 401 MB | dead 0% (autovacuum ±15 s), ukuran berhenti tumbuh |

## Titik integrasi antarkomponen

- **Metrik aplikasi** di `app:8000/metrics`: latensi per endpoint, status pool, dan `siakad_scenario_enabled{scenario=..}`.
- **Anotasi Grafana** dari tabel `chaos_event`, yang mencatat setiap ON/FIX/OFF skenario.
- **`application_name` yang jelas** pada setiap sesi simulasi (`siakad-api`, `siakad-api-leaky`, `siakad-job-rekonsiliasi-*`,
  `siakad-tukar-kelas-*`, `siakad-job-update-nilai`). Agen memakainya untuk menemukan pelaku di `pg_stat_activity`
  dan menerapkan whitelist tindakan.
- **Data uji JMeter** dari `GET /admin/loadtest-data/{jenis}.csv` (`mahasiswa`, `dosen`, `war`, `swap_a`, `swap_b`, `pembayaran`, `search`).
- **Label alert** `scenario` dan `category` pada setiap rule. Agen mencantumkannya di laporan; label ini tidak dikirim ke LLM.

## Operasional

```bash
docker compose logs -f agent                                             # jejak kerja agen
docker compose exec db bash -c 'tail -f $PGDATA/log/postgresql-*.log'    # log PostgreSQL (slow query, lock, deadlock)
docker compose exec db psql -U siakad -d siakad -f /seed/seed.sql        # seed ulang, lalu: docker compose restart app
docker compose exec db psql -U postgres -d siakad -c "ANALYZE"           # segarkan statistik setelah Docker mati tidak bersih
docker compose down                                                      # berhenti, data tetap
docker compose down -v                                                   # hapus semua data
```

## Dokumentasi lanjutan

| Dokumen | Isi |
|---|---|
| [docs/DEMO.md](docs/DEMO.md) | persiapan demo, langkah uji tiap skenario, troubleshooting |
| [docs/erd.md](docs/erd.md) | ERD dan index |
| [monitoring/README.md](monitoring/README.md) | metrik, dashboard, alert rule |
| [loadtest/JMETER.md](loadtest/JMETER.md) | test plan JMeter, parameter, cara membaca hasil |
| [agent/AGENT.md](agent/AGENT.md), [agent/ALUR.md](agent/ALUR.md) | cara kerja agen, policy tindakan, resume report |
