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
    class A,B,C,D,E,F,G,O done;
    class H,I,J,K,L,M,N,P,Q,R todo;
```

Hijau = sudah ada di skeleton; kuning = tahap berikutnya.

## Tahap dan status

| Tahap | Isi | Status |
|---|---|---|
| 0 | Terima webhook, deduplikasi berdasar `fingerprint`, simpan insiden (file JSON) | selesai |
| 1 | Snapshot: sesi per state, sesi aktif, antrean lock + root blocker, `pg_locks`, query teratas, dead tuple, setting | selesai |
| 2 | Diagnosis per `category` (tabel di bawah) | berikutnya |
| 3 | Tindakan aman: dry-run dulu, whitelist, batas waktu, log aksi | berikutnya |
| 4 | Resume report ke Telegram + Markdown/PDF | berikutnya |
| 5 | Laporan harian terjadwal | berikutnya |

## Usulan diagnosis dan tindakan per kategori

Label `category` sudah dikirim oleh alert Tim B. Isi kolom ini perlu disepakati tim sebelum tahap 2–3 dibuat.

| `category` | Alert | Diagnosis dari snapshot | Tindakan otomatis (usulan) | Rekomendasi |
|---|---|---|---|---|
| `slow_query` | QueryLatencyHigh | query dengan `mean_ms` tertinggi; `EXPLAIN (GENERIC_PLAN)` mencari Seq Scan di tabel besar | tidak ada | `CREATE INDEX` yang hilang |
| `lock` | LockWaitsHigh | root blocker + jumlah sesi yang antre | `pg_cancel_backend` root blocker bila umur transaksi melewati ambang | persempit lock, pakai UPDATE atomik |
| `connection` | ConnectionsHigh | sesi `idle in transaction` tertua per aplikasi | `pg_terminate_backend` sesi idle lama milik aplikasi non-whitelist | pool koneksi, `idle_in_transaction_session_timeout` |
| `transaction` | LongTransaction | transaksi tertua + aplikasi pemiliknya | cancel/terminate job pelaku (mis. `siakad-job-rekonsiliasi-*`) | panggilan eksternal di luar transaksi |
| `deadlock` | DeadlockDetected | jumlah deadlock + query tukar kelas | tidak ada | urutan kunci konsisten (`ORDER BY id`) |
| `temp_file`, `resource` | TempFilesHigh, CpuHigh | query dengan `temp_blks_written` terbesar | cancel query laporan yang melewati ambang | materialized view, naikkan `work_mem` |
| `bloat` | DeadTupleRatioHigh | tabel dengan `dead_pct` tertinggi | `VACUUM (ANALYZE)` tabel itu | autovacuum agresif per tabel |
| `cache` | CacheHitLow | cache hit + query dengan `shared_blks_read` besar | tidak ada | tambah memori / index |
| `availability` | PostgresExporterDown, PostgresUnreachable | cek koneksi dari agen | tidak ada | notifikasi saja |

## Aturan keselamatan (usulan)

1. **`DRY_RUN=true` sebagai bawaan**: agen hanya mencatat apa yang *akan* dilakukan sampai tim menyalakan eksekusi.
2. **Whitelist (jangan disentuh)**: sesi `siakad-agent`, `postgres_exporter`, sesi milik superuser, dan sesi non-client (autovacuum, replikasi).
3. Aksi hanya pada sesi yang melewati ambang umur, satu aksi per sesi, dengan jeda antar aksi.
4. Setiap aksi dicatat: waktu, pid, aplikasi, query, alasan, hasil.
5. Aksi destruktif (`terminate`) hanya untuk aplikasi pelaku yang dikenali lewat `application_name`; sisanya cukup `cancel` atau rekomendasi.

## Keputusan yang masih terbuka

- **Isi whitelist dan ambang umur** tiap aksi: perlu disepakati dengan Tim A (pembuat skenario) dan Tim B (pemilik alert).
- **`VACUUM`** di PostgreSQL 16 hanya boleh dijalankan pemilik tabel (`siakad`). Role `agent` belum bisa; opsinya memberi agen akses lewat role pemilik atau membuat fungsi `SECURITY DEFINER`.
- **Log deadlock**: agen belum membaca file log PostgreSQL. Untuk skenario deadlock diagnosis awalnya dari `pg_stat_database.deadlocks` dan query yang aktif.
- **Resume report**: format akhir (Markdown dan/atau PDF) dan isi pesan Telegram.
