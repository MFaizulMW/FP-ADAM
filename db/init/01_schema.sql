-- =====================================================================
-- Skema SIAKAD (Sistem Informasi Akademik) untuk simulasi performa DB
-- Semua objek dimiliki role "siakad".
-- Index sekunder TIDAK dibuat di sini, tetapi di akhir db/seed/seed.sql
-- (lebih cepat dibuat setelah data dimuat, dan sebagian sengaja di-DROP
-- oleh skenario "missing_index").
-- =====================================================================
SET ROLE siakad;

CREATE TABLE program_studi (
    id        smallserial PRIMARY KEY,
    kode      varchar(10) NOT NULL UNIQUE,
    nama      text        NOT NULL,
    fakultas  text        NOT NULL
);

CREATE TABLE periode (
    id        smallserial PRIMARY KEY,
    kode      varchar(20) NOT NULL UNIQUE,          -- mis. 2026/2027-GANJIL
    tahun     smallint    NOT NULL,
    semester  varchar(6)  NOT NULL CHECK (semester IN ('GANJIL', 'GENAP')),
    urutan    smallint    NOT NULL UNIQUE,          -- 0 = periode paling awal
    mulai     date        NOT NULL,
    selesai   date        NOT NULL,
    aktif     boolean     NOT NULL DEFAULT false
);
-- hanya boleh ada satu periode aktif
CREATE UNIQUE INDEX uq_periode_aktif ON periode (aktif) WHERE aktif;

CREATE TABLE dosen (
    id             serial PRIMARY KEY,
    nidn           varchar(12) NOT NULL,
    nama           text        NOT NULL,
    email          text,
    prodi_id       smallint    NOT NULL REFERENCES program_studi (id),
    password_hash  text        NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE mahasiswa (
    id             serial PRIMARY KEY,
    nim            varchar(12) NOT NULL,           -- unik lewat idx_mahasiswa_nim
    nama           text        NOT NULL,
    email          text,
    prodi_id       smallint    NOT NULL REFERENCES program_studi (id),
    angkatan       smallint    NOT NULL,
    status         varchar(10) NOT NULL DEFAULT 'AKTIF'
                   CHECK (status IN ('AKTIF', 'CUTI', 'LULUS', 'DO')),
    dosen_wali_id  integer     REFERENCES dosen (id),
    password_hash  text        NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE mata_kuliah (
    id         serial PRIMARY KEY,
    kode       varchar(12) NOT NULL UNIQUE,
    nama       text        NOT NULL,
    sks        smallint    NOT NULL CHECK (sks BETWEEN 1 AND 6),
    semester   smallint    CHECK (semester BETWEEN 1 AND 8),   -- NULL = MK pilihan lintas semester
    prodi_id   smallint    REFERENCES program_studi (id),      -- NULL = MK universitas (MKU)
    jenis      varchar(10) NOT NULL DEFAULT 'WAJIB' CHECK (jenis IN ('WAJIB', 'PILIHAN'))
);

CREATE TABLE kelas (
    id              serial PRIMARY KEY,
    mata_kuliah_id  integer     NOT NULL REFERENCES mata_kuliah (id),
    periode_id      smallint    NOT NULL REFERENCES periode (id),
    dosen_id        integer     REFERENCES dosen (id),
    kode_kelas      varchar(5)  NOT NULL,
    hari            smallint    NOT NULL CHECK (hari BETWEEN 1 AND 7),  -- 1 = Senin
    jam_mulai       time        NOT NULL,
    jam_selesai     time        NOT NULL,
    ruang           varchar(20),
    kuota           smallint    NOT NULL CHECK (kuota > 0),
    terisi          smallint    NOT NULL DEFAULT 0,
    updated_at      timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT uq_kelas UNIQUE (periode_id, mata_kuliah_id, kode_kelas),
    CONSTRAINT ck_kelas_terisi CHECK (terisi >= 0 AND terisi <= kuota)
);

CREATE TABLE krs (
    id            bigserial PRIMARY KEY,
    mahasiswa_id  integer     NOT NULL REFERENCES mahasiswa (id),
    kelas_id      integer     NOT NULL REFERENCES kelas (id),
    periode_id    smallint    NOT NULL REFERENCES periode (id),
    status        varchar(10) NOT NULL DEFAULT 'DISETUJUI'
                  CHECK (status IN ('DIAJUKAN', 'DISETUJUI', 'DITOLAK')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    -- sengaja diawali kelas_id: pencarian KRS per mahasiswa bergantung
    -- pada idx_krs_mahasiswa (target skenario missing_index)
    CONSTRAINT uq_krs_kelas_mahasiswa UNIQUE (kelas_id, mahasiswa_id)
);

CREATE TABLE nilai (
    id            bigserial PRIMARY KEY,
    krs_id        bigint       NOT NULL UNIQUE REFERENCES krs (id) ON DELETE CASCADE,
    mahasiswa_id  integer      NOT NULL,       -- denormalisasi untuk transkrip
    kelas_id      integer      NOT NULL,
    nilai_angka   numeric(5,2) CHECK (nilai_angka BETWEEN 0 AND 100),
    nilai_huruf   varchar(2),
    bobot         numeric(3,2),
    dinilai_oleh  integer      REFERENCES dosen (id),
    updated_at    timestamptz  NOT NULL DEFAULT now()
);

CREATE TABLE pembayaran (
    id            bigserial PRIMARY KEY,
    mahasiswa_id  integer       NOT NULL REFERENCES mahasiswa (id),
    periode_id    smallint      NOT NULL REFERENCES periode (id),
    jenis         varchar(20)   NOT NULL DEFAULT 'UKT',
    jumlah        numeric(12,2) NOT NULL,
    status        varchar(10)   NOT NULL DEFAULT 'BELUM' CHECK (status IN ('BELUM', 'LUNAS')),
    jatuh_tempo   date          NOT NULL,
    dibayar_at    timestamptz,
    ref_gateway   text,
    CONSTRAINT uq_pembayaran UNIQUE (mahasiswa_id, periode_id, jenis)
);

-- ---------------------------------------------------------------------
-- Konversi nilai angka -> huruf / bobot (skala 4)
-- ---------------------------------------------------------------------
CREATE FUNCTION fn_nilai_huruf(v numeric) RETURNS varchar
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN v >= 85 THEN 'A'  WHEN v >= 80 THEN 'AB'
                WHEN v >= 70 THEN 'B'  WHEN v >= 65 THEN 'BC'
                WHEN v >= 55 THEN 'C'  WHEN v >= 40 THEN 'D'
                ELSE 'E' END
$$;

CREATE FUNCTION fn_nilai_bobot(v numeric) RETURNS numeric
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $$
    SELECT CASE WHEN v >= 85 THEN 4.0  WHEN v >= 80 THEN 3.5
                WHEN v >= 70 THEN 3.0  WHEN v >= 65 THEN 2.5
                WHEN v >= 55 THEN 2.0  WHEN v >= 40 THEN 1.0
                ELSE 0.0 END
$$;

-- ---------------------------------------------------------------------
-- Materialized view: dipakai mode perbaikan skenario "heavy_report"
-- (laporan dibaca dari hasil pra-agregasi, bukan join 2 juta baris).
-- ---------------------------------------------------------------------
CREATE MATERIALIZED VIEW mv_rekap_ipk AS
SELECT m.id                                          AS mahasiswa_id,
       m.nim,
       m.nama,
       m.angkatan,
       ps.kode                                       AS prodi,
       sum(n.bobot * mk.sks) / nullif(sum(mk.sks), 0) AS ipk,
       sum(mk.sks)::int                              AS total_sks
FROM nilai n
JOIN kelas k          ON k.id  = n.kelas_id
JOIN mata_kuliah mk   ON mk.id = k.mata_kuliah_id
JOIN mahasiswa m      ON m.id  = n.mahasiswa_id
JOIN program_studi ps ON ps.id = m.prodi_id
GROUP BY m.id, m.nim, m.nama, m.angkatan, ps.kode
WITH NO DATA;

CREATE UNIQUE INDEX uq_mv_rekap_ipk ON mv_rekap_ipk (mahasiswa_id);
CREATE INDEX idx_mv_rekap_ipk_prodi ON mv_rekap_ipk (prodi, angkatan);

-- ---------------------------------------------------------------------
-- Tabel kontrol simulasi (chaos)
-- ---------------------------------------------------------------------
CREATE TABLE chaos_scenario (
    name        text PRIMARY KEY,
    enabled     boolean     NOT NULL DEFAULT false,
    fixed       boolean     NOT NULL DEFAULT false,
    params      jsonb       NOT NULL DEFAULT '{}'::jsonb,
    updated_at  timestamptz NOT NULL DEFAULT now()
);

-- Log setiap ON/OFF/FIX: bisa dipakai sebagai anotasi Grafana
-- (SELECT ts AS time, scenario || ' ' || action AS text FROM chaos_event ...)
CREATE TABLE chaos_event (
    id        bigserial PRIMARY KEY,
    ts        timestamptz NOT NULL DEFAULT now(),
    scenario  text        NOT NULL,
    action    text        NOT NULL,
    params    jsonb,
    note      text
);
CREATE INDEX idx_chaos_event_ts ON chaos_event (ts);

RESET ROLE;
