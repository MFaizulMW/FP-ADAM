# Alur agen follow-up SIAKAD

Agen adalah layanan kecil (`agent:8080`) yang bekerja setelah Grafana mendeteksi masalah:
**alert masuk → ambil bukti dari database → diagnosis → tindakan aman → laporan**.

```mermaid
flowchart TD
    A["Grafana: alert firing / resolved"] -->|"POST /webhook"| B["Agen menerima payload<br/>dan langsung membalas 200"]
    B --> C{"Status alert?"}

    C -->|"firing"| D{"Sudah ada insiden terbuka<br/>untuk fingerprint ini?"}
    D -->|"ya: Grafana kirim ulang tiap 1 jam"| E["Catat repeat, lewati"]
    D -->|"tidak"| F["Buat insiden baru"]
    F --> G["TAHAP 1 - Snapshot database<br/>pg_stat_activity, pg_locks,<br/>pg_stat_statements, statistik tabel"]
    G --> H["TAHAP 2 - Diagnosis<br/>analisis dipilih dari label category"]
    H --> I{"TAHAP 3 - Perlu tindakan?<br/>aman dan bukan sesi whitelist?"}
    I -->|"ya, DRY_RUN=false"| J["Jalankan: cancel / terminate / VACUUM"]
    I -->|"ya, DRY_RUN=true"| K["Catat: akan melakukan ... saja"]
    I -->|"tidak: perlu keputusan manusia"| L["Rekomendasi saja,<br/>mis. perintah CREATE INDEX"]
    J --> M["Catat log aksi"]
    K --> M
    L --> M
    M --> N["TAHAP 4 - Resume report<br/>Telegram + file Markdown/PDF"]

    C -->|"resolved"| O["Snapshot sesudah pulih,<br/>tutup insiden"]
    O --> P["Resume report akhir:<br/>kondisi sebelum vs sesudah"]
    P --> N

    Q["Jadwal harian"] --> R["TAHAP 5 - Laporan harian<br/>ringkasan insiden dan slow query"]

    classDef done fill:#d4edda,stroke:#2e7d32,color:#000;
    classDef todo fill:#fff3cd,stroke:#b58900,color:#000;
    class A,B,C,D,E,F,G,H,I,J,K,L,M,O done;
    class N,P,Q,R todo;
```

Hijau = sudah ada; kuning = tahap berikutnya (resume report dan laporan harian).

## Tahap dan status

| Tahap | Isi | Status |
|---|---|---|
| 0 | Terima webhook, deduplikasi berdasar `fingerprint`, simpan insiden (file JSON) | selesai |
| 1 | Snapshot: sesi per state, sesi aktif, antrean lock + root blocker, `pg_locks`, query teratas, dead tuple, setting | selesai |
| 2 | Diagnosis per `category` | selesai untuk `lock`, `connection`, `transaction`; kategori lain hanya tersimpan snapshot-nya |
| 3 | Tindakan aman: dry-run bawaan, kebijakan per aplikasi, verifikasi ulang, log audit | selesai untuk ketiga kategori |
| 4 | Resume report ke Telegram + Markdown/PDF | berikutnya |
| 5 | Laporan harian terjadwal | berikutnya |

## Diagnosis dan tindakan per kategori

| `category` | Alert | Diagnosis | Tindakan otomatis | Status |
|---|---|---|---|---|
| `lock` | LockWaitsHigh | pemegang lock teratas (root blocker) + seluruh antrean di belakangnya; membedakan **macet** dan **kontensi** | macet (diam atau satu query berjalan ≥ 30 dtk): `terminate` bila `idle in transaction`, `cancel` bila aktif. Kontensi: tidak ada tindakan | selesai |
| `connection` | ConnectionsHigh | komposisi state koneksi dan aplikasi pemilik; kebocoran = `idle in transaction` ≥ 50% | `terminate` sesi `idle in transaction` yang diam ≥ 20 dtk milik aplikasi yang diizinkan | selesai |
| `transaction` | LongTransaction | transaksi ≥ 60 dtk, tabel yang dikunci, jumlah sesi yang ditahan | `terminate` bila diam ≥ 20 dtk; `cancel` bila satu query berjalan ≥ 60 dtk; transaksi panjang yang aktif bekerja tidak ditindak | selesai |
| `slow_query` | QueryLatencyHigh | top query + `EXPLAIN (GENERIC_PLAN)` | tidak ada; rekomendasi `CREATE INDEX` | belum |
| `deadlock` | DeadlockDetected | counter deadlock + log PostgreSQL | tidak ada | belum |
| `temp_file`, `resource` | TempFilesHigh, CpuHigh | query dengan `temp_blks_written` terbesar | cancel query laporan | belum |
| `bloat` | DeadTupleRatioHigh | tabel dengan `dead_pct` tertinggi | `VACUUM (ANALYZE)` (perlu hak pemilik tabel) | belum |
| `cache`, `availability` | CacheHitLow, Postgres*Down | cache hit; cek koneksi | tidak ada | belum |

**Kontensi vs macet.** Umur transaksi pemegang lock tidak bisa dipakai: umur itu sudah menghitung waktu antre sebelum ia mendapat lock,
sehingga pada war KRS pemegang yang hanya memegang lock 0,3 dtk tampak "berumur puluhan detik". Ukurannya adalah **lama sesi berada di state sekarang**
(diam untuk `idle in transaction`, lama query untuk `active`). Menghentikan pemegang yang hanya sebentar memegang lock tidak mengurangi antrean dan hanya
menggagalkan permintaan pengguna, maka untuk kontensi agen menyarankan perbaikan desain (UPDATE atomik), bukan membunuh sesi.

## Aturan keselamatan (berlaku di kode)

1. **`AGENT_DRY_RUN=true` bawaan.** Agen hanya mencatat `AKAN terminate pid ...`. Hanya nilai `false`/`0`/`no`/`off` yang menyalakan eksekusi.
2. **Kebijakan per `application_name`** ([policy.py](siakad_agent/policy.py), bersumber dari tabel tim Simulasi). Aplikasi tak dikenal tidak pernah dihentikan.

   | application_name | cancel | terminate |
   |---|---|---|
   | `siakad-api-leaky` | ya | ya |
   | `siakad-job-rekonsiliasi-N` | ya | ya |
   | `siakad-api` (pool normal) | ya | **tidak** |
   | `siakad-job-update-nilai`, `siakad-tukar-kelas-N` | tidak | tidak |
   | `siakad-chaos-admin`, `siakad-panel-status`, `siakad-agent`, `postgres_exporter`; role `postgres`/`monitor`/`agent` | **dilindungi** | **dilindungi** |

3. **Verifikasi ulang tepat sebelum bertindak**: sesi masih ada, `client backend`, `application_name`, `backend_start` (bukan pid yang dipakai ulang),
   `xact_start` (transaksi yang sama), state, dan umurnya masih di atas ambang. Bila ada yang berubah, tindakan dilewati.
4. Maksimal `AGENT_MAX_ACTIONS` (100) tindakan per insiden; satu pid ditindak sekali per payload.
5. Setiap hasil (termasuk yang dilewati dan alasannya) ditulis ke `actions.jsonl` dan ke insiden.

Ambang (environment, bawaan): `AGENT_LOCK_ROOT_MIN_AGE_S=30`, `AGENT_CONN_IDLE_MIN_AGE_S=20`, `AGENT_TX_MAX_AGE_S=60`, `AGENT_MAX_ACTIONS=100`.

## Keputusan yang masih terbuka

- **Persetujuan tim** atas tabel kebijakan dan ambang di atas (terutama: apakah `terminate` pada `siakad-job-rekonsiliasi-N` boleh otomatis saat demo).
- **`VACUUM`** di PostgreSQL 16 hanya boleh dijalankan pemilik tabel (`siakad`). Role `agent` belum bisa; opsinya memberi agen akses lewat role pemilik atau fungsi `SECURITY DEFINER`.
- **Log deadlock**: usul membaca file log lewat volume `pgdata` yang di-mount read-only ke container agen (lebih sempit daripada hak `pg_read_server_files`).
- **Resume report**: format akhir (Markdown dan/atau PDF) dan isi pesan Telegram.
