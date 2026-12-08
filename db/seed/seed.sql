-- =====================================================================
-- Seed data SIAKAD (idempoten: aman dijalankan ulang, data lama dihapus)
--
--   docker compose exec db psql -U siakad -d siakad -f /seed/seed.sql
--   docker compose exec db psql -U siakad -d siakad -v n_mahasiswa=8000 -f /seed/seed.sql
--
-- Model data:
--   * 15 periode: 2019/2020-GANJIL ... 2026/2027-GANJIL (periode aktif)
--   * 8 angkatan (2019-2026) x 10 prodi; tiap mahasiswa mengambil 7 MK
--     per semester selama maksimal 8 semester.
--   * n_mahasiswa=50000 -> ~2,1 juta KRS, ~1,9 juta nilai, ~47 rb kelas.
--   * Semua akun (mahasiswa & dosen) berpassword: password123
--   * Kelas khusus untuk skenario di periode aktif:
--       MKU901-A  "Kecerdasan Buatan Terapan" kuota 40, kosong  -> war KRS
--       MKU902-A/B "Basis Data Lanjut" kuota 80, masing2 40 peserta -> tukar kelas / deadlock
-- =====================================================================
\set ON_ERROR_STOP on
\if :{?n_mahasiswa}
\else
  \set n_mahasiswa 50000
\endif
\timing on

SET client_min_messages = warning;
SET maintenance_work_mem = '512MB';
SET work_mem = '64MB';
SET synchronous_commit = off;

SELECT greatest(1, ceil(:n_mahasiswa / 80.0 / 45))::int AS n_kelas \gset
\echo '>> n_mahasiswa =' :n_mahasiswa ', kelas paralel per MK =' :n_kelas

BEGIN;

\echo '>> [1/9] Hapus data & index lama'
DROP INDEX IF EXISTS idx_mahasiswa_nim, idx_mahasiswa_nama_trgm, idx_mahasiswa_prodi_angkatan,
                     idx_dosen_nidn, idx_kelas_dosen, idx_krs_mahasiswa, idx_nilai_mahasiswa,
                     idx_nilai_kelas, idx_pembayaran_periode_status;
TRUNCATE nilai, krs, pembayaran, kelas, mata_kuliah, mahasiswa, dosen, periode, program_studi
    RESTART IDENTITY CASCADE;
ALTER TABLE nilai RESET (autovacuum_enabled, autovacuum_vacuum_scale_factor,
                         autovacuum_vacuum_threshold, autovacuum_vacuum_cost_delay);
SELECT setseed(0.42);

-- nama-nama untuk generator
CREATE TEMP TABLE _nama ON COMMIT DROP AS SELECT
  ARRAY['Adi','Agus','Ahmad','Aisyah','Andi','Anisa','Arif','Ayu','Bagus','Bayu',
        'Budi','Citra','Dandi','Dewi','Dian','Dimas','Eka','Fajar','Fikri','Fitri',
        'Galih','Gilang','Hana','Hendra','Indah','Intan','Joko','Kartika','Lestari','Lukman',
        'Maya','Muhammad','Nadia','Nanda','Nur','Putri','Rafi','Rahmat','Rani','Rizky',
        'Sari','Siti','Taufik','Tika','Umar','Wahyu','Wulan','Yoga','Yusuf','Zahra'] AS depan,
  ARRAY['','','','','Dwi','Tri','Putra','Ayu','Nur','Adi','Eka','Sri'] AS tengah,
  ARRAY['Pratama','Saputra','Wijaya','Santoso','Hidayat','Nugroho','Kusuma','Setiawan','Purnomo','Siregar',
        'Nasution','Harahap','Simanjuntak','Lubis','Rahman','Hakim','Firmansyah','Gunawan','Halim','Iskandar',
        'Kurniawan','Lesmana','Maulana','Mahendra','Permana','Ramadhan','Sembiring','Tanjung','Utomo','Wibowo',
        'Yulianto','Zulkarnain','Anggraini','Rahayu','Susanti','Wulandari','Fauzi','Syahputra','Hasibuan','Pangaribuan',
        'Sitompul','Daulay','Rangkuti','Ginting','Tarigan','Manurung','Situmorang','Panjaitan','Sinaga','Prasetyo'] AS belakang;

\echo '>> [2/9] Program studi, periode, dosen'
INSERT INTO program_studi (kode, nama, fakultas) VALUES
  ('IF', 'Teknik Informatika', 'Fakultas Teknologi Informasi'),
  ('SI', 'Sistem Informasi',   'Fakultas Teknologi Informasi'),
  ('TK', 'Teknik Komputer',    'Fakultas Teknologi Informasi'),
  ('TE', 'Teknik Elektro',     'Fakultas Teknologi Elektro'),
  ('TI', 'Teknik Industri',    'Fakultas Teknologi Industri'),
  ('TM', 'Teknik Mesin',       'Fakultas Teknologi Industri'),
  ('MA', 'Matematika',         'Fakultas Sains'),
  ('ST', 'Statistika',         'Fakultas Sains'),
  ('MN', 'Manajemen',          'Fakultas Bisnis'),
  ('AK', 'Akuntansi',          'Fakultas Bisnis');

INSERT INTO periode (kode, tahun, semester, urutan, mulai, selesai, aktif)
SELECT format('%s/%s-%s', y, y + 1, CASE WHEN s = 1 THEN 'GANJIL' ELSE 'GENAP' END),
       y,
       CASE WHEN s = 1 THEN 'GANJIL' ELSE 'GENAP' END,
       2 * (y - 2019) + (s - 1),
       CASE WHEN s = 1 THEN make_date(y, 8, 15)     ELSE make_date(y + 1, 2, 1)  END,
       CASE WHEN s = 1 THEN make_date(y + 1, 1, 15) ELSE make_date(y + 1, 7, 15) END,
       (y = 2026 AND s = 1)
FROM generate_series(2019, 2026) y, generate_series(1, 2) s
WHERE NOT (y = 2026 AND s = 2)
ORDER BY y, s;

-- 100 dosen per prodi; id dosen prodi p = (p-1)*100+1 .. p*100
INSERT INTO dosen (nidn, nama, email, prodi_id, password_hash)
SELECT nidn,
       format('Dr. %s %s, M.%s', n.depan[1 + (g * 7) % 50], n.belakang[1 + (g * 13) % 50],
              (ARRAY['Kom.','T.','Sc.','M.'])[1 + g % 4]),
       format('dosen%s@univ.ac.id', nidn),
       ((g - 1) / 100) + 1,
       encode(sha256(convert_to(nidn || ':password123', 'UTF8')), 'hex')
FROM generate_series(1, 1000) g
CROSS JOIN _nama n
CROSS JOIN LATERAL (SELECT lpad((((g - 1) / 100) + 1)::text, 2, '0') || lpad(g::text, 8, '0') AS nidn) x
ORDER BY g;

\echo '>> [3/9] Mata kuliah'
INSERT INTO mata_kuliah (kode, nama, sks, semester, prodi_id, jenis)
SELECT ps.kode || lv || lpad(k::text, 2, '0'),
       replace(nm.daftar[(lv - 1) * 7 + k], '{prodi}', ps.nama),
       (ARRAY[2, 3, 3, 2, 3, 3, 2])[k],
       lv, ps.id, 'WAJIB'
FROM program_studi ps
CROSS JOIN generate_series(1, 8) lv
CROSS JOIN generate_series(1, 7) k
CROSS JOIN (SELECT ARRAY[
  'Pengantar {prodi}','Kalkulus I','Fisika Dasar','Bahasa Indonesia','Pendidikan Pancasila','Bahasa Inggris I','Logika dan Pemikiran Kritis',
  'Kalkulus II','Statistika Dasar','Pendidikan Kewarganegaraan','Bahasa Inggris II','Dasar Pemrograman','Pengantar Ekonomi','Etika Profesi',
  'Matematika Diskrit','Aljabar Linear','Metode Numerik','Manajemen Proyek','Sistem Basis Data','{prodi} Dasar I','Komunikasi Efektif',
  'Probabilitas dan Statistika','Riset Operasi','Sistem Informasi Manajemen','Analisis Data','Kewirausahaan','{prodi} Dasar II','Pemodelan Sistem',
  'Metodologi Penelitian','Optimasi','Simulasi Sistem','Analisis Keputusan','Topik Lanjut {prodi} I','Praktikum Terpadu','Manajemen Kualitas',
  'Keamanan Informasi','Data Mining','Sistem Pendukung Keputusan','Ekonomi Teknik','Topik Lanjut {prodi} II','Seminar {prodi}','Hukum dan Etika Bisnis',
  'Kerja Praktik','Kapita Selekta {prodi}','Inovasi dan Teknologi','Pengolahan Data Besar','Analitik Bisnis','Tata Kelola Organisasi','Proposal Tugas Akhir',
  'Tugas Akhir','Seminar Hasil','Etika dan Profesionalisme','Kuliah Kerja Nyata','Studi Independen','Pengembangan Karir','Komprehensif {prodi}'
] AS daftar) nm
ORDER BY ps.id, lv, k;

INSERT INTO mata_kuliah (kode, nama, sks, semester, prodi_id, jenis) VALUES
  ('MKU901', 'Kecerdasan Buatan Terapan', 3, NULL, NULL, 'PILIHAN'),
  ('MKU902', 'Basis Data Lanjut',         3, NULL, NULL, 'PILIHAN');

\echo '>> [4/9] Mahasiswa'
-- id g -> angkatan = 2019 + (g-1)%8, prodi = ((g-1)/8)%10 + 1, urut = (g-1)/80
INSERT INTO mahasiswa (nim, nama, email, prodi_id, angkatan, status, dosen_wali_id, password_hash, created_at)
SELECT x.nim,
       trim(regexp_replace(n.depan[1 + floor(random() * 50)::int] || ' ' ||
                           n.tengah[1 + floor(random() * 12)::int] || ' ' ||
                           n.belakang[1 + floor(random() * 50)::int], '\s+', ' ', 'g')),
       x.nim || '@student.univ.ac.id',
       s.prodi,
       s.angkatan,
       CASE WHEN s.angkatan <= 2022 THEN 'LULUS'
            WHEN g % 97 = 0         THEN 'CUTI'
            ELSE 'AKTIF' END,
       (s.prodi - 1) * 100 + (s.urut % 100) + 1,
       encode(sha256(convert_to(x.nim || ':password123', 'UTF8')), 'hex'),
       make_date(s.angkatan, 8, 1)
FROM generate_series(1, :n_mahasiswa) g
CROSS JOIN _nama n
CROSS JOIN LATERAL (SELECT 2019 + (g - 1) % 8 AS angkatan, ((g - 1) / 8) % 10 + 1 AS prodi, (g - 1) / 80 AS urut) s
CROSS JOIN LATERAL (SELECT s.angkatan::text || lpad(s.prodi::text, 2, '0') || lpad((s.urut + 1)::text, 4, '0') AS nim) x
ORDER BY g;

\echo '>> [5/9] Kelas'
-- MK semester L untuk angkatan a dibuka pada periode dengan urutan = 2*(a-2019) + (L-1)
INSERT INTO kelas (mata_kuliah_id, periode_id, dosen_id, kode_kelas, hari, jam_mulai, jam_selesai, ruang, kuota)
SELECT mk.id,
       p.id,
       (mk.prodi_id - 1) * 100 + ((mk.id * 7 + c * 13) % 100) + 1,
       chr(65 + c),
       CASE WHEN x.kk <= 5 THEN x.kk ELSE x.kk - 5 END,
       CASE WHEN x.kk <= 5 THEN time '07:30' ELSE time '10:15' END,
       CASE WHEN x.kk <= 5 THEN time '10:00' ELSE time '12:45' END,
       format('%s-%s%s', ps.kode, mk.semester, lpad((c + 1)::text, 2, '0')),
       50
FROM periode p
JOIN generate_series(2019, 2026) a ON p.urutan - 2 * (a - 2019) BETWEEN 0 AND 7
JOIN mata_kuliah mk   ON mk.prodi_id IS NOT NULL AND mk.semester = p.urutan - 2 * (a - 2019) + 1
JOIN program_studi ps ON ps.id = mk.prodi_id
CROSS JOIN generate_series(0, :n_kelas - 1) c
CROSS JOIN LATERAL (SELECT right(mk.kode, 2)::int AS kk) x;

-- kelas khusus skenario (Sabtu, tidak bentrok dengan jadwal reguler)
INSERT INTO kelas (mata_kuliah_id, periode_id, dosen_id, kode_kelas, hari, jam_mulai, jam_selesai, ruang, kuota)
SELECT mk.id, p.id, 1, v.kode_kelas, 6, v.mulai, v.selesai, v.ruang, v.kuota
FROM periode p
CROSS JOIN (VALUES ('MKU901', 'A', time '08:00', time '10:30', 'AULA-1',  40),
                   ('MKU902', 'A', time '13:00', time '15:30', 'LAB-DB1', 80),
                   ('MKU902', 'B', time '13:00', time '15:30', 'LAB-DB2', 80)) v(mk, kode_kelas, mulai, selesai, ruang, kuota)
JOIN mata_kuliah mk ON mk.kode = v.mk
WHERE p.aktif;

\echo '>> [6/9] KRS (~2 juta baris)'
INSERT INTO krs (mahasiswa_id, kelas_id, periode_id, status, created_at)
SELECT m.id, k.id, p.id, 'DISETUJUI',
       p.mulai::timestamptz - interval '7 days' + random() * interval '6 days'
FROM mahasiswa m
JOIN periode p      ON p.urutan - 2 * (m.angkatan - 2019) BETWEEN 0 AND 7
JOIN mata_kuliah mk ON mk.prodi_id = m.prodi_id
                   AND mk.semester = p.urutan - 2 * (m.angkatan - 2019) + 1
JOIN kelas k        ON k.periode_id = p.id
                   AND k.mata_kuliah_id = mk.id
                   AND k.kode_kelas = chr(65 + (right(m.nim, 4)::int - 1) % :n_kelas)
WHERE NOT (p.aktif AND m.status = 'CUTI');

-- 80 mahasiswa aktif pertama mengisi kelas paralel MKU902-A dan MKU902-B
INSERT INTO krs (mahasiswa_id, kelas_id, periode_id, status)
SELECT s.id, k.id, k.periode_id, 'DISETUJUI'
FROM (SELECT id, row_number() OVER (ORDER BY id) AS rn
      FROM mahasiswa WHERE status = 'AKTIF' AND angkatan BETWEEN 2023 AND 2025
      ORDER BY id LIMIT 80) s
JOIN kelas k        ON k.kode_kelas = CASE WHEN s.rn <= 40 THEN 'A' ELSE 'B' END
JOIN mata_kuliah mk ON mk.id = k.mata_kuliah_id AND mk.kode = 'MKU902'
JOIN periode p      ON p.id = k.periode_id AND p.aktif;

UPDATE kelas k SET terisi = x.c
FROM (SELECT kelas_id, count(*) AS c FROM krs GROUP BY kelas_id) x
WHERE k.id = x.kelas_id;

\echo '>> [7/9] Nilai (~1,9 juta baris, hanya periode yang sudah selesai)'
INSERT INTO nilai (krs_id, mahasiswa_id, kelas_id, nilai_angka, nilai_huruf, bobot, dinilai_oleh, updated_at)
SELECT s.krs_id, s.mahasiswa_id, s.kelas_id, s.v, fn_nilai_huruf(s.v), fn_nilai_bobot(s.v), s.dosen_id, s.selesai
FROM (
    SELECT krs.id AS krs_id, krs.mahasiswa_id, krs.kelas_id, k.dosen_id, p.selesai::timestamptz AS selesai,
           -- kemampuan per mahasiswa (62..91) + noise ~N(0,7)
           round(least(100, greatest(20,
                 62 + abs(hashtext(m.nim)) % 30 + (random() + random() + random() - 1.5) * 14))::numeric, 2) AS v
    FROM krs
    JOIN kelas k     ON k.id = krs.kelas_id
    JOIN periode p   ON p.id = krs.periode_id AND NOT p.aktif
    JOIN mahasiswa m ON m.id = krs.mahasiswa_id
) s;

\echo '>> [8/9] Pembayaran'
INSERT INTO pembayaran (mahasiswa_id, periode_id, jenis, jumlah, status, jatuh_tempo, dibayar_at, ref_gateway)
SELECT s.mahasiswa_id, s.periode_id, 'UKT', s.jumlah, s.status, s.jatuh_tempo,
       CASE WHEN s.status = 'LUNAS' THEN (s.jatuh_tempo - (random() * 20)::int)::timestamptz END,
       CASE WHEN s.status = 'LUNAS' THEN 'VA' || upper(substr(md5(random()::text), 1, 12)) END
FROM (
    SELECT m.id AS mahasiswa_id, p.id AS periode_id,
           (ARRAY[2500000, 4000000, 5500000, 7000000])[1 + m.id % 4] AS jumlah,
           CASE WHEN p.aktif AND random() < 0.3 THEN 'BELUM' ELSE 'LUNAS' END AS status,
           p.mulai - 7 AS jatuh_tempo
    FROM mahasiswa m
    JOIN periode p ON p.urutan - 2 * (m.angkatan - 2019) BETWEEN 0 AND 7
) s;

\echo '>> [9/9] Index, materialized view, reset status skenario'
CREATE UNIQUE INDEX idx_mahasiswa_nim ON mahasiswa (nim);
CREATE INDEX idx_mahasiswa_nama_trgm ON mahasiswa USING gin (nama gin_trgm_ops);
CREATE INDEX idx_mahasiswa_prodi_angkatan ON mahasiswa (prodi_id, angkatan);
CREATE UNIQUE INDEX idx_dosen_nidn ON dosen (nidn);
CREATE INDEX idx_kelas_dosen ON kelas (dosen_id, periode_id);
CREATE INDEX idx_krs_mahasiswa ON krs (mahasiswa_id, periode_id);
CREATE INDEX idx_nilai_mahasiswa ON nilai (mahasiswa_id);
CREATE INDEX idx_nilai_kelas ON nilai (kelas_id);
CREATE INDEX idx_pembayaran_periode_status ON pembayaran (periode_id, status);

REFRESH MATERIALIZED VIEW mv_rekap_ipk;

UPDATE chaos_scenario SET enabled = false, fixed = false, updated_at = now();
INSERT INTO chaos_event (scenario, action, note)
VALUES ('*', 'SEED', format('seed ulang: %s mahasiswa', :n_mahasiswa));

COMMIT;

\echo '>> VACUUM ANALYZE'
VACUUM (ANALYZE) program_studi, periode, dosen, mahasiswa, mata_kuliah, kelas, krs, nilai, pembayaran, mv_rekap_ipk;

-- statistik query seed tidak relevan untuk monitoring: mulai dari nol
-- (pg_stat_reset() sengaja TIDAK dipakai karena ikut mengosongkan n_live_tup per tabel)
SELECT pg_stat_statements_reset();

SELECT 'mahasiswa' AS tabel, count(*) AS baris FROM mahasiswa
UNION ALL SELECT 'dosen', count(*) FROM dosen
UNION ALL SELECT 'kelas', count(*) FROM kelas
UNION ALL SELECT 'krs', count(*) FROM krs
UNION ALL SELECT 'nilai', count(*) FROM nilai
UNION ALL SELECT 'pembayaran', count(*) FROM pembayaran;
