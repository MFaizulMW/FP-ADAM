# Panduan Demo — Database Performance Monitoring (SIAKAD)

Satu masalah diikuti dari awal sampai pulih:
**skenario dinyalakan → dashboard berubah → alert Grafana → Telegram → agen mendiagnosis, bertindak, dan mengirim resume → FIX → alert pulih + resume "PULIH"**.

| Pilar penilaian | Yang ditunjukkan |
|---|---|
| 1. Simulasi | panel SIAKAD `localhost:8000/panel`, 7 skenario ON / FIX / OFF |
| 2. Monitoring + alert | Grafana `localhost:3000` (3 dashboard, 11 alert rule), notifikasi Telegram |
| 3. Load test | JMeter lewat `loadtest/run.py` (baseline, S1, S2, S3): tabel before/after |
| 4. Agen | `localhost:8080`: diagnosis, tindakan aman, resume report ke grup Telegram |

---

## A. Persiapan (H-1, jangan dilakukan saat demo)

### 1. Perangkat
- Docker Desktop menyala, RAM untuk Docker ≥ 4 GB.
- Python 3.9+.
- Apache JMeter 5.6.x dengan Java 17+. `jmeter` harus ada di `PATH`, atau set `JMETER_HOME`.
- `curl` (Git Bash). Semua perintah di bawah dijalankan dari root repo.

### 2. Bot Telegram dan `.env`
1. `cp .env.example .env`.
2. Masukkan bot ke grup tim. Grup dan bot memakai token yang sama untuk Grafana dan agen.
3. **Token**: dari @BotFather → `TELEGRAM_BOT_TOKEN`.
4. **Chat ID grup**: kirim pesan apa saja di grup, misalnya `/start@nama_bot`, lalu buka
   `https://api.telegram.org/bot<TOKEN>/getUpdates` di browser. Salin `"chat":{"id":-100…}` → `TELEGRAM_CHAT_ID`.
   Tanda minus ikut disalin. Link undangan `t.me/+…` **bukan** chat ID.
   - Bila `getUpdates` kosong, privacy mode bot menyaring pesan. Mention bot-nya, atau matikan privacy lewat @BotFather (`/setprivacy` → Disable).
5. Biarkan `AGENT_DRY_RUN=true` dulu (lihat bagian D).
6. `.env` sudah di-`.gitignore`. Jangan commit token.

### 3. Menyalakan stack
```bash
docker compose up -d --build --wait          # pertama kali ±3–5 menit (seed 2 juta baris nilai)
docker compose ps                            # semua healthy

# role database untuk agen: hanya perlu bila volume DB dibuat sebelum 03_agent_role.sh ada
MSYS_NO_PATHCONV=1 docker compose exec db bash /docker-entrypoint-initdb.d/03_agent_role.sh
MSYS_NO_PATHCONV=1 docker compose exec db bash /docker-entrypoint-initdb.d/04_agent_reader_role.sh
```

### 4. Cek satu per satu
| Cek | Perintah / URL | Harus terlihat |
|---|---|---|
| Aplikasi | `localhost:8000/panel` | 7 kartu skenario, semua OFF |
| Prometheus | `localhost:9090/targets` | semua target UP |
| Grafana | `localhost:3000` (admin / `GRAFANA_ADMIN_PASSWORD`) | folder **SIAKAD**: 3 dashboard; Alerting → 11 rule *Normal* |
| Telegram (Grafana) | Alerting → Contact points → `telegram-siakad` → **Test** | pesan uji di grup |
| Agen | `curl localhost:8080/health` dan `curl localhost:8080/health/db` | `"telegram_report": true`, `"dry_run": true`; `/health/db` login role `agent` berhasil |
| Telegram (agen) | `curl -X POST localhost:8080/debug/telegram-test` | "🧪 Uji koneksi agen SIAKAD" di grup |
| JMeter | `cd loadtest && python run.py fetch-data` | CSV di `loadtest/data/` |

### 5. Gladi (sangat disarankan)
Jalankan sekali S1 dan S3 (bagian C) dari awal sampai pulih. Catat lama tiap tahap di laptop demo, lalu `curl -X POST -H "X-Admin-Token: siakad-admin" localhost:8000/admin/reset`.
Siapkan juga hasil JMeter before/after (`loadtest/results/summary.csv` + report HTML) **sebelum** hari demo.
Satu run JMeter memakan beberapa menit, jadi saat demo cukup tunjukkan hasilnya, atau jalankan satu run singkat.

### 6. Tata layar saat demo
- Tab 1: panel `localhost:8000/panel`.
- Tab 2: Grafana dashboard **siakad-scenarios**, rentang *Last 15 minutes*, refresh 5 s.
- Tab 3: Grafana → Alerting → Alert rules.
- Tab 4: Telegram grup (desktop / web).
- Terminal: `docker compose logs -f agent`.

---

## B. Alur demo (±15–20 menit)

1. **Konteks (1 mnt)**: aplikasi transaksi lambat dan timeout, jadi tim membangun ekosistem simulasi + monitoring + load test + agen.
   Tunjukkan diagram arsitektur (README) dan ERD (`docs/erd.md`).
2. **Kondisi normal (2 mnt)**: dashboard hijau, latency rendah, koneksi ±20/100. Tunjukkan hasil JMeter `baseline`.
3. **Skenario utama, S1 Missing index (5 mnt)**: dari ON sampai Telegram, resume agen, FIX, pulih (langkah lengkap di C).
4. **Skenario kedua, S3 Connection exhaustion (4 mnt)**: memperlihatkan agen yang bertindak memutus sesi bocor (lihat D).
5. **Skenario cepat, S6 Deadlock (2 mnt)**: alert langsung menyala (`for: 0s`).
6. **Load test (2 mnt)**: tabel `summary.csv` before vs after (S1/S2/S3) dan report HTML JMeter.
7. **Resume & riwayat (1 mnt)**: `localhost:8080/incidents`, `…/incidents/<id>/report`, anotasi chaos di Grafana.
8. Sisanya (S2, S4, S5, S7) cukup ditunjukkan bila ditanya; langkahnya ada di bagian C.

---

## C. Langkah uji per skenario

Pola umum setiap skenario:

```bash
T='-H X-Admin-Token:siakad-admin -H Content-Type:application/json'
curl -X POST $T localhost:8000/admin/scenario/<nama>/on -d '{"workers": N}'   # atau tombol ON di panel
#   … tunggu alert → Telegram (Grafana) → resume agen 🔴
curl -X POST $T localhost:8000/admin/scenario/<nama>/fix/on                   # perbaikan, skenario tetap ON
#   … tunggu alert Normal → Telegram "RESOLVED" → resume agen ✅ PULIH
curl -X POST $T localhost:8000/admin/scenario/<nama>/off                      # kembalikan ke normal
```

Waktu tunggu: rule dievaluasi tiap 10 s, lalu harus bertahan selama `for`, lalu `group_wait` 10 s.
Jadi Telegram masuk ±(`for` + 20 s) setelah kondisi melewati ambang. Resume agen menyusul beberapa detik setelahnya.

| # | Skenario (`nama`) | Cara memicu | Alert (ambang, `for`) | Perkiraan alert masuk | Diagnosis agen | FIX → bukti pulih |
|---|---|---|---|---|---|---|
| 1 | `missing_index` | ON `{"workers": 8}` **atau** `python run.py run s1 --mode before -D KEEP=true` | **QueryLatencyHigh**: rata-rata query > 500 ms, 1m | ±1,5 mnt | `slow_query`: Seq Scan pada tabel besar, rekomendasi CREATE INDEX | `CREATE INDEX` (puluhan detik); latency ±3.800 → ±50 ms |
| 2 | `krs_war` | ON `{"workers": 30, "hold_ms": 300}` **atau** `run s2 --mode before -D USERS=300` | **LockWaitsHigh**: sesi menunggu lock > 5, 1m | ±1,5 mnt | `lock`: root blocker + rantai sesi yang menunggu | UPDATE atomik; lock wait 19 → ±2 |
| 3 | `connection_exhaustion` | ON `{"workers": 10}` **atau** `run s3 --mode before` | **ConnectionsHigh**: koneksi > 80% max, 1m | ±1,5 mnt | `connection`: sesi `siakad-api-leaky` *idle in transaction*, rencana **terminate** | pool kembali; koneksi 97 → ±21 |
| 4 | `heavy_report` | ON `{"workers": 4}` | **TempFilesHigh**: temp > 100 MB per 2 mnt, 0s (+ **CpuHigh** > 85%, 2m, tergantung CPU laptop) | ±30 dtk | `temp_file` / `resource`: query laporan yang menulis temp file | materialized view + `work_mem` 8MB; laporan ±0,2 s tanpa temp file, alert pulih ±2–3 mnt setelah FIX (jendela `increase[2m]`) |
| 5 | `long_transaction` | ON (default: 1 sesi job, 300 dtk) | **LongTransaction**: umur transaksi > 60 s, 10s | ±1,5 mnt | `transaction`: sesi `siakad-job-rekonsiliasi-*`, rencana **terminate** | `idle_in_transaction_session_timeout=30s`; sesi job diputus ±30 s |
| 6 | `deadlock` | ON (default 4 worker tukar kelas) | **DeadlockDetected**: deadlock bertambah dalam 5 mnt, 0s | ±20–30 dtk | `deadlock`: dua arah tukar kelas A→B vs B→A | urutan kunci konsisten; counter berhenti naik. **Alert baru Normal ±5 mnt** kemudian (jendela `increase[5m]`) |
| 7 | `table_bloat` | ON (default 10 batch × 10% tiap 5 s) | **DeadTupleRatioHigh**: dead tuple > 20%, 1m | ±2 mnt | `bloat`: tabel `nilai`, autovacuum mati, job UPDATE massal | autovacuum agresif + VACUUM; dead tuple 33% → 0% |

Rule lain: **PostgresExporterDown**, **PostgresUnreachable**, **CacheHitLow** (`scenario=umum`).
Uji cepat ketersediaan: `docker compose stop postgres-exporter`, tunggu ±1,5 mnt, lalu `docker compose start postgres-exporter`.

### Uji lewat browser (paling mudah)
Buka `http://localhost:8000/uji`. Klik **Uji otomatis** pada satu skenario, atau **Uji semua (1–7)**. Halaman menampilkan
langkah yang sedang berjalan, status 11 alert Grafana, insiden agen (tombol **Lihat resume**), dan tabel hasil (**Salin CSV**).
Jangan tutup tab selama uji berjalan; **Hentikan & matikan semua** mematikan seluruh skenario.

### Menjalankan semua skenario otomatis (terminal)
```bash
python scripts/uji_skenario.py                    # 7 skenario berurutan, ±40–50 menit
python scripts/uji_skenario.py --skenario 1,3,6   # sebagian saja
```
Tiap skenario: tunggu semua alert normal → ON → tunggu FIRING + resume 🔴 → FIX → tunggu normal + ✅ PULIH → OFF.
Di akhir tercetak tabel lama-sampai-alert / lama-sampai-pulih / status Telegram (juga disimpan ke `loadtest/results/uji-skenario-*.csv`).
Ctrl+C mematikan semua skenario.

### Yang ditunjukkan di setiap skenario
1. **Panel**: kartu skenario berubah ON. Status DB (koneksi, lock, transaksi terlama) ikut berubah.
2. **Grafana dashboard**: panel terkait naik, ada garis anotasi "ON" (dari tabel `chaos_event`).
3. **Alert rules**: status *Pending* lalu *Firing*.
4. **Telegram**: pesan Grafana (alert menyala), disusul **🔴 RESUME INSIDEN** dari agen yang berisi akar masalah, bukti, tindakan, rekomendasi, dan kondisi DB.
5. **Log agen**: `docker compose logs -f agent` memperlihatkan `INSIDEN BARU`, `SNAPSHOT`, diagnosis & tindakan, lalu `RESUME REPORT`; saat pulih `INSIDEN SELESAI`.
6. **FIX**: grafik turun, rule kembali *Normal*. Telegram menerima pesan RESOLVED dari Grafana, disusul **✅ PULIH** (durasi + metrik sebelum → sesudah).
7. **OFF**: sebelum pindah skenario. `POST /admin/reset` mematikan semuanya sekaligus.

### Load test JMeter (pilar 3)
```bash
cd loadtest
python run.py run baseline
python run.py run s1 --mode before    &&  python run.py run s1 --mode after
python run.py run s2 --mode before    &&  python run.py run s2 --mode after
python run.py run s3 --mode before    &&  python run.py run s3 --mode after
```
- Plan mengatur skenario sendiri (setUp/tearDown), jadi **jangan** menekan panel selama run. Jalankan satu plan pada satu waktu.
- Hasil ada di `results/summary.csv` (n, error %, avg, p95, p99, throughput) dan `results/<run>/report/index.html`.
- Tambahkan `-D KEEP=true` agar skenario tetap ON setelah run. Alert dan agen bisa dilihat dengan beban dari JMeter.

---

## D. Agen: dry-run vs eksekusi

- **Bawaan `AGENT_DRY_RUN=true`**: agen hanya **merencanakan** tindakan. Resume menampilkan "TINDAKAN AGEN [DRY-RUN]: N direncanakan".
  Ini aman untuk semua skenario.
- **Menunjukkan eksekusi nyata** (S3 atau S5): set `AGENT_DRY_RUN=false` di `.env`, lalu `docker compose up -d agent`.
  - Agen memutus sesi `siakad-api-leaky` atau `siakad-job-rekonsiliasi-*` sesuai policy.
  - Pool normal `siakad-api` hanya boleh di-*cancel*, tidak pernah di-*terminate*.
  - Resume menampilkan status "berhasil", dan koneksi atau umur transaksi turun **sebelum** FIX dijalankan.
  - Kembalikan ke `true` setelah demo.
- Riwayat dan laporan:
  - `curl localhost:8080/incidents`
  - `curl localhost:8080/incidents/<id>/report?phase=resolved`
  - Kirim ulang ke grup: `curl -X POST localhost:8080/incidents/<id>/report/send`

---

## E. Masalah yang sering terjadi

| Gejala | Penyebab / solusi |
|---|---|
| Tidak ada pesan Telegram sama sekali | `.env` belum diisi, atau container belum dibuat ulang setelah `.env` diubah: `docker compose up -d grafana agent`. |
| Grafana mengirim, agen tidak | `curl localhost:8080/health` → lihat `telegram_detail`. Coba `/debug/telegram-test`. |
| `chat not found` / `Forbidden` | chat ID salah (harus `-100…`) atau bot belum masuk / dikeluarkan dari grup. |
| Alert tidak menyala di S1/S2/S3 | beban kurang: naikkan `workers`, atau pakai JMeter. Alert butuh kondisi bertahan selama `for`. |
| Alert deadlock lama pulih | normal: jendela `increase[5m]`. |
| `/health/db` gagal login | role `agent` belum ada; jalankan `03_agent_role.sh` dan `04_agent_reader_role.sh` (bagian A.3). |
| Pesan berulang tiap 1 jam | `repeat_interval: 1h`. Agen tidak mengirim resume untuk repeat. |
| Demo berikutnya kacau | `POST /admin/reset` dan `POST /admin/stats/reset`, tunggu semua rule *Normal*. |
