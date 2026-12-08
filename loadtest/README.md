# Load Test — JMeter (tim C)

Simpan test plan `.jmx` di folder ini, data CSV di `loadtest/data/`, hasil run di `loadtest/results/` (di-ignore git).

## Data uji dari aplikasi

```bash
mkdir -p loadtest/data
for k in mahasiswa dosen war swap_a swap_b pembayaran search; do
  curl -s -H "X-Admin-Token: siakad-admin" "localhost:8000/admin/loadtest-data/$k.csv?limit=500" -o loadtest/data/$k.csv
done
```

| CSV | Kolom | Untuk |
|---|---|---|
| `mahasiswa.csv` | nim,password | baseline: login → jadwal → kelas → transkrip |
| `search.csv` | q | skenario 1: `GET /api/mahasiswa?q=${q}` |
| `war.csv` | nim,password,kelas_id | skenario 2: 300 user `POST /api/krs` ke kelas yang sama |
| `swap_a.csv` / `swap_b.csv` | nim,password,dari_kelas_id,ke_kelas_id | skenario 6: dua thread group bertukar arah; tiap iterasi tukar lalu tukar balik |
| `pembayaran.csv` | nim,password,tagihan_id | skenario 5: `POST /api/pembayaran/${tagihan_id}/bayar` |
| `dosen.csv` | nidn,password,kelas_id | input nilai: `GET /api/dosen/kelas/${kelas_id}/peserta` → `POST /api/nilai` |

Ambil ulang `war.csv` setelah `POST /admin/krs-war/reset`, dan `swap_*.csv` setelah uji deadlock bila keanggotaan kelas berubah.

## Alur per run

1. `POST /admin/reset` dan `POST /admin/stats/reset`
2. Jalankan baseline (semua skenario OFF) → simpan report HTML
3. `POST /admin/scenario/<nama>/on` → jalankan test plan skenario → simpan report (*before*)
4. `POST /admin/scenario/<nama>/fix/on` → jalankan lagi (*after*)
5. `POST /admin/scenario/<nama>/off`

JMeter: login dengan JSON Extractor `$.access_token`, lalu HTTP Header Manager `Authorization: Bearer ${token}`.
Set *response timeout* ±20 s supaya 503/504 dari aplikasi terbaca sebagai error, bukan hang.
