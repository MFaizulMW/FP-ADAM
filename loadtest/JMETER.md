# Uji beban JMeter (tim C)

Isi folder ini (Minggu 1): test plan **baseline** dan **skenario 1–3**. Skenario 4–7, stress test, dan soak test menyusul di Minggu 2.

```
loadtest/
├── jmeter/
│   ├── 01_baseline.jmx                  login → jadwal → ambil KRS (kondisi normal)
│   ├── 02_s1_missing_index.jmx          100 user cari mahasiswa/transkrip, 5 menit
│   ├── 03_s2_krs_war.jmx                300 user serentak ambil 1 kelas, ramp-up 10 dtk
│   └── 04_s3_connection_exhaustion.jmx  spike 500 user dalam 30 dtk
├── data/            CSV data uji (diunduh run.py, tidak di-commit)
├── results/         hasil run (JTL, laporan HTML, summary.csv; tidak di-commit)
├── tools/gen_jmx.py pembangkit semua .jmx
└── run.py           unduh data, jalankan plan, ringkas hasil
```

## Prasyarat

- Apache JMeter 5.6.x (Java 17+). Set `JMETER_HOME` atau pastikan `jmeter` ada di `PATH`.
- Python 3.9+ untuk `run.py` (tanpa pustaka tambahan).
- Stack berjalan: `docker compose up -d --build --wait`, aplikasi di `http://localhost:8000`.

## Langkah cepat

```bash
cd loadtest
python run.py fetch-data                    # sekali saja (atau ulangi bila seed berubah)

python run.py run baseline                  # pembanding kondisi normal
python run.py run s1 --mode off             # skenario 1, kondisi normal
python run.py run s1 --mode before          # skenario 1 ON (masalah)
python run.py run s1 --mode after           # skenario 1 ON + FIX (perbaikan)
```

Setelah run, `run.py` mencetak tabel ringkas (n, error %, rata-rata, p95, p99, throughput) dan menambah satu baris ke
`results/summary.csv`. Laporan HTML ada di `results/<plan>-<mode>-<waktu>/report/index.html`.

Jalankan **satu plan pada satu waktu**. Plan mengatur kondisi sendiri lewat endpoint admin, jadi jangan menyalakan
skenario lewat panel selama run.

## Mode off / before / after

Tiap plan skenario punya `setUp` dan `tearDown` yang memanggil API admin, sehingga tidak perlu menyalakan skenario manual.

| `--mode` | setUp | tearDown |
|---|---|---|
| `off` | `/admin/reset` + reset `pg_stat_statements` | – (plan 3 tetap mengosongkan kelas war) |
| `before` | seperti off, lalu `/admin/scenario/<nama>/on` (parameter `workers: 0` karena beban dari JMeter) | `/admin/scenario/<nama>/off` |
| `after` | seperti before, lalu `/admin/scenario/<nama>/fix/on` | `/admin/scenario/<nama>/off` |

Tambahkan `-D KEEP=true` bila skenario ingin dibiarkan ON setelah test (untuk melihat alert Grafana atau agen).
`/admin/reset` di setUp juga memberi titik awal yang bersih sehingga hasil antar run sebanding.
Mode `after` skenario 1 memanggil `CREATE INDEX` di tabel 2 juta baris; panggilan itu bisa makan puluhan detik (timeout setUp 180 dtk).

## Parameter

Semua diberikan dengan `-D NAMA=nilai` (diteruskan sebagai `-JNAMA=nilai`).

| Parameter | Baseline | S1 | S2 | S3 |
|---|---|---|---|---|
| `USERS` | 50 | 100 | 300 | 500 |
| `RAMP` (dtk) | 30 | 30 | 10 | 30 |
| `DURATION` (dtk) | 300 | 300 | – (1 iterasi) | 180 |
| Parameter khusus | – | – | `HOLD_MS=300`, `SYNC_TIMEOUT_MS=45000` | `LEAK_SECONDS=60` |

Umum: `SETTLE_MS=5000` (jeda setelah skenario dinyalakan), `KEEP=false`, `ADMIN_TOKEN`, `--url`.
Contoh: `python run.py run s2 --mode before -D HOLD_MS=500`.

## Cara membaca hasil

**Definisi error.** Respons bisnis yang wajar tidak dihitung error, hanya kegagalan sistem:

| Sampler | Dianggap sukses | Dianggap error |
|---|---|---|
| login, jadwal, kelas, cari, transkrip, DELETE KRS | 200 | 5xx (503 pool/DB habis, 504 statement timeout), timeout 30 dtk, koneksi ditolak |
| `POST /api/krs` baseline | 201, 400, 409 (SKS penuh/bentrok/kelas penuh) | 5xx, timeout |
| `POST /api/krs` war (S2) | 201 (maks. 40 kursi), 409 (kelas penuh) | 5xx, timeout, 401 (login gagal) |

Di S2 hanya 40 dari 300 user yang mendapat 201; itu benar, bukan kegagalan. Gejalanya adalah 503/504 dan latensi tinggi.

**Acuan dari tim A** (laptop 12 CPU, beban lebih kecil, jadi sifatnya indikatif):

| Skenario | off | before | after |
|---|---|---|---|
| S1 · 20 user | avg 75 ms, p95 247 ms | avg 3.813 ms, p95 8.805 ms | avg 54 ms, p95 138 ms |
| S2 · 150 user | – | 66% request 503 | 0 error |
| S3 · 300 user | 21 koneksi | 93% request 503 | 0 error |

Dengan 100/300/500 user di plan ini, angka *before* akan lebih parah.

**Saat before, banyak login ikut gagal** (S3). Plan menghentikan sesi yang gagal login (tidak mengirim request lanjutan), jadi 401 palsu tidak mengotori hitungan error.

## Template tabel hasil (untuk laporan)

| Skenario | Mode | User | Error % | Avg (ms) | p95 (ms) | Throughput (rps) | Alert yang firing |
|---|---|---:|---:|---:|---:|---:|---|
| baseline | off | 50 | | | | | – |
| S1 missing_index | before | 100 | | | | | `QueryLatencyHigh` |
| S1 missing_index | after | 100 | | | | | – |
| S2 krs_war | before | 300 | | | | | `LockWaitsHigh` |
| S2 krs_war | after | 300 | | | | | – |
| S3 connection_exhaustion | before | 500 | | | | | `ConnectionsHigh` |
| S3 connection_exhaustion | after | 500 | | | | | – |

`results/summary.csv` berisi semua kolom angka; kolom "alert" diisi dari Grafana/Telegram.

## Status verifikasi

Sudah diperiksa: semua `.jmx` adalah XML valid dengan struktur `hashTree` yang benar, dan `run.py` diuji
(unduh data, validasi prasyarat, penyusunan perintah, ringkasan hasil) terhadap server tiruan.

**Smoke test di JMeter 5.6.3 (Java 21) terhadap stack SIAKAD nyata, 15-12-2026:** keempat plan jalan tanpa error.

| Plan | Mode | Beban | Request | Error |
|---|---|---|---|---|
| baseline | off | 2 user, 20 s | 164 | 0% |
| s1 | off | 4 user, 20 s | 158 | 0% |
| s2 | off | 4 user, 20 s | 11 | 0% |
| s3 | off | 4 user, 20 s | 308 | 0% |

Perintah smoke test (ulangi bila plan diubah):

```bash
python run.py run baseline -D USERS=2 -D DURATION=20 -D RAMP=2
```

Periksa `results/.../report/index.html`: tidak boleh ada error di `ADMIN ...` (token admin salah → test berhenti di setUp)
atau di `POST /api/auth/login` (data CSV tidak cocok). Bila ada properti JMeter yang berperilaku berbeda,
perbaiki di `tools/gen_jmx.py` lalu jalankan `python tools/gen_jmx.py`. Jangan edit `.jmx` di GUI lalu
menjalankan ulang generator, karena file akan tertimpa.

## Asumsi & catatan

- Baseline memakai `war.csv` (mahasiswa AKTIF yang belum ambil kelas `MKU901-A`), mengambil kelas itu lalu membatalkannya
  supaya kuota 40 tidak habis. Beban baseline ada di jalur normal (UPDATE atomik), bukan jalur war.
- S1: login hanya sekali per user (login memakai index NIM yang di-DROP, sehingga login terus-menerus akan mengaburkan
  beban pencarian). Pencarian memakai `search.csv`, transkrip memakai NIM hasil pencarian.
- S3: saat koneksi penuh, `postgres_exporter` ikut gagal konek sehingga metrik kosong sesaat; alert `PostgresUnreachable` bisa ikut firing.
- Jumlah baris `war.csv` harus ≥ `USERS` di S2 (`run.py` memeriksanya). Unduh ulang dengan `python run.py fetch-data --kind war --limit 500`.
