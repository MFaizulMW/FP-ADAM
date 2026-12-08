# ERD SIAKAD

Skema lengkap: [db/init/01_schema.sql](../db/init/01_schema.sql). Data: [db/seed/seed.sql](../db/seed/seed.sql).

```mermaid
erDiagram
    program_studi ||--o{ mahasiswa : "punya"
    program_studi ||--o{ dosen : "punya"
    program_studi ||--o{ mata_kuliah : "menawarkan"
    dosen ||--o{ mahasiswa : "wali"
    dosen ||--o{ kelas : "mengampu"
    mata_kuliah ||--o{ kelas : "dibuka sebagai"
    periode ||--o{ kelas : "berlangsung di"
    mahasiswa ||--o{ krs : "mengambil"
    kelas ||--o{ krs : "berisi"
    krs ||--o| nilai : "dinilai"
    mahasiswa ||--o{ pembayaran : "membayar"
    periode ||--o{ pembayaran : "tagihan"

    program_studi {
        smallint id PK
        varchar kode UK
        text nama
        text fakultas
    }
    periode {
        smallint id PK
        varchar kode UK
        smallint urutan UK
        date mulai
        date selesai
        bool aktif
    }
    dosen {
        int id PK
        varchar nidn UK
        text nama
        smallint prodi_id FK
        text password_hash
    }
    mahasiswa {
        int id PK
        varchar nim UK
        text nama
        smallint prodi_id FK
        smallint angkatan
        varchar status
        int dosen_wali_id FK
    }
    mata_kuliah {
        int id PK
        varchar kode UK
        text nama
        smallint sks
        smallint semester
        smallint prodi_id FK
    }
    kelas {
        int id PK
        int mata_kuliah_id FK
        smallint periode_id FK
        int dosen_id FK
        varchar kode_kelas
        smallint hari
        time jam_mulai
        smallint kuota
        smallint terisi
    }
    krs {
        bigint id PK
        int mahasiswa_id FK
        int kelas_id FK
        smallint periode_id FK
        varchar status
    }
    nilai {
        bigint id PK
        bigint krs_id FK
        int mahasiswa_id
        int kelas_id
        numeric nilai_angka
        varchar nilai_huruf
        numeric bobot
    }
    pembayaran {
        bigint id PK
        int mahasiswa_id FK
        smallint periode_id FK
        numeric jumlah
        varchar status
        text ref_gateway
    }
```

## Volume data (seed default, `SEED_N_MAHASISWA=50000`)

| Tabel | Baris | Keterangan |
|---|---:|---|
| mahasiswa | 50.000 | 8 angkatan (2019–2026) × 10 prodi × 625; angkatan ≤ 2022 berstatus LULUS |
| dosen | 1.000 | 100 per prodi |
| mata_kuliah | 562 | 7 MK × 8 semester × 10 prodi + 2 MK khusus skenario |
| kelas | ±47.000 | 14 kelas paralel per MK per periode |
| krs | ±2,1 juta | 7 MK per semester |
| nilai | ±1,9 juta | semua KRS di periode yang sudah selesai |
| pembayaran | 300.000 | UKT per semester; ±30% periode aktif masih BELUM |

## Index & kaitannya dengan skenario

| Index | Dipakai oleh | Skenario |
|---|---|---|
| `idx_mahasiswa_nim` (unique) | login, transkrip per NIM | di-DROP oleh **missing_index** |
| `idx_mahasiswa_nama_trgm` (GIN pg_trgm) | cari mahasiswa `ILIKE '%..%'` | di-DROP oleh **missing_index** |
| `idx_krs_mahasiswa` | jadwal, validasi KRS, transkrip | di-DROP oleh **missing_index** |
| `idx_nilai_mahasiswa` | transkrip, IPK pada pencarian | di-DROP oleh **missing_index** |
| `uq_krs_kelas_mahasiswa` | peserta kelas, cegah KRS ganda | – |
| `mv_rekap_ipk` (materialized view) | laporan rekap IPK mode perbaikan | perbaikan **heavy_report** |
