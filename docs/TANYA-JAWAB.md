# Bank Tanya-Jawab Presentasi — Database Performance Monitoring (SIAKAD)

Pertanyaan yang mungkin muncul saat demo, dikelompokkan dari yang umum ke yang teknis.
Jawaban ditulis singkat (2–4 kalimat) supaya mudah diucapkan. Angka berasal dari hasil uji project ini.

**Daftar isi**
- [A. Umum](#a-umum) — gambaran, alasan memilih teknologi
- [B. Simulasi & skenario](#b-simulasi--skenario-pilar-1)
- [C. Monitoring & alert](#c-monitoring--alert-pilar-2)
- [D. Load test JMeter](#d-load-test-jmeter-pilar-3)
- [E. Agen](#e-agen-pilar-4)
- [F. Konsep database yang sering ditanyakan](#f-konsep-database-yang-sering-ditanyakan)
- [G. Pertanyaan menjebak & kritis](#g-pertanyaan-menjebak--kritis)
- [Angka penting untuk dihafal](#angka-penting-untuk-dihafal)

---

## A. Umum

**A1. Jelaskan project ini dalam satu menit.**
Kami membangun ekosistem untuk memicu, memantau, menguji, dan menindaklanjuti penurunan performa PostgreSQL.
Studi kasusnya SIAKAD: 7 skenario sengaja merusak database, Prometheus dan Grafana mendeteksinya lalu mengirim alert ke Telegram,
JMeter mengukur dampaknya sebelum dan sesudah perbaikan, dan agen otomatis memeriksa database lalu mengirim resume penyebab dan rekomendasi.

**A2. Kenapa memilih SIAKAD sebagai studi kasus?**
SIAKAD punya pola beban yang mudah dipahami dan realistis: war KRS (banyak orang berebut kuota), laporan IPK (query berat),
dan pembayaran (transaksi dengan pihak luar). Datanya juga besar: 50 ribu mahasiswa, ±2,1 juta KRS, dan ±1,9 juta nilai,
sehingga masalah performa benar-benar terasa.

**A3. Kenapa sengaja merusak database sendiri, bukan memantau sistem sungguhan?**
Ada tiga alasan. Pertama, kami tidak punya sistem produksi. Kedua, karena kami sendiri yang merusak, kami tahu penyebab sebenarnya,
sehingga bisa menguji apakah alert dan agen menemukan penyebab yang benar. Ketiga, skenario bisa diulang dan dibandingkan before/after dengan angka.

**A4. Kenapa PostgreSQL?**
Sesuai preferensi soal. PostgreSQL juga punya alat observasi bawaan yang lengkap: `pg_stat_statements` (statistik query),
`pg_stat_activity` (siapa sedang apa), `pg_locks` (kunci), `EXPLAIN` (rencana eksekusi), dan `auto_explain`.

**A5. Kenapa Prometheus + Grafana, bukan alat lain?**
Keduanya open source, standar industri, dan saling melengkapi. Prometheus menyimpan metrik berbentuk deret waktu.
Grafana menampilkan dashboard sekaligus mengelola alert, dan bisa mengirim ke Telegram serta webhook tanpa kode tambahan.

**A6. Bagaimana semua komponen berjalan?**
Semua komponen dijalankan dengan Docker Compose: 7 container (db, app, postgres-exporter, node-exporter, prometheus, grafana, agent).
Satu perintah `docker compose up -d --build --wait` menyalakan semuanya, sehingga setiap anggota tim mendapat lingkungan yang sama.

**A7. Apa alur satu insiden dari awal sampai akhir?**
Skenario ON → gejala muncul di database → Prometheus mengumpulkan metrik setiap 10 detik → Grafana mengevaluasi rule setiap 10 detik
→ setelah melewati ambang selama durasi `for`, alert dikirim ke Telegram dan ke agen → agen mengambil snapshot, mendiagnosis, bertindak,
lalu mengirim 🔴 RESUME INSIDEN → FIX diterapkan → alert pulih → agen mengirim ✅ PULIH dengan perbandingan sebelum/sesudah.

**A8. Berapa lama dari masalah muncul sampai tim tahu?**
Sekitar 1–1,5 menit untuk alert dengan `for: 1m`. Hasil uji: missing index 1:32, war KRS 1:18, koneksi habis 1:11.
Untuk deadlock (`for: 0s`) dan temp file, hanya ±7–30 detik. Resume agen menyusul 2–15 detik setelah alert.

---

## B. Simulasi & skenario (pilar 1)

**B1. Apa saja 7 skenarionya?**
1 index hilang, 2 war KRS (antrean lock), 3 koneksi habis, 4 laporan berat (temp file), 5 transaksi lama (idle in transaction),
6 deadlock, 7 table bloat (dead tuple). Ketujuhnya mewakili penyebab umum database lambat: query, lock, koneksi, memori, transaksi, dan pemeliharaan.

**B2. Bagaimana skenario dipicu secara teknis?**
Aplikasi punya dua jalur kode untuk setiap fitur: jalur "bermasalah" dan jalur "perbaikan". Endpoint `/admin/scenario/<nama>/on`
mengaktifkan jalur bermasalah atau mengubah database (misalnya DROP index, mematikan autovacuum). `/fix/on` mengaktifkan perbaikannya.
Setiap perubahan dicatat di tabel `chaos_event`, yang tampil sebagai anotasi di grafik Grafana.

**B3. Kenapa FIX dijalankan saat skenario masih ON, bukan langsung dimatikan?**
Supaya terbukti bahwa perbaikannya yang menyelesaikan masalah. Pemicunya (beban, worker) tetap berjalan; yang berubah hanya perbaikannya.
Kalau skenario langsung dimatikan, kita tidak tahu masalahnya hilang karena perbaikan atau karena bebannya berhenti.

**B4. Dari mana beban (load) untuk memicu masalah?**
Ada dua sumber. Skenario 1–3 dibebani JMeter atau worker internal aplikasi (`workers`). Skenario 5–7 membawa bebannya sendiri,
misalnya job rekonsiliasi, worker tukar kelas, atau job UPDATE massal, karena masalahnya memang berasal dari proses internal.

**B5. (S1) Bagaimana index hilang membuat query lambat?**
Index adalah "daftar isi". Tanpa index, PostgreSQL harus membaca seluruh tabel (Seq Scan); di tabel nilai berarti ±1,9 juta baris setiap pencarian.
Hasil: rata-rata 75 ms menjadi 3.813 ms, p95 8.805 ms. Setelah index dibuat ulang: 54 ms.

**B6. (S2) Kenapa war KRS menyebabkan antrean?**
Kode bermasalah mengunci baris kelas (`SELECT … FOR UPDATE`) lalu melakukan validasi lambat (300 ms) sambil tetap memegang kunci.
Semua mahasiswa yang berebut kelas yang sama harus mengantre: lock wait sampai 19 sesi dan 66% request gagal.
Perbaikannya: validasi dulu, lalu satu UPDATE atomik `WHERE terisi < kuota`, sehingga kunci hanya dipegang milidetik.

**B7. (S3) Kenapa koneksi bisa habis?**
Setiap request membuka koneksi baru tanpa pool dan tidak menutupnya (status *idle in transaction*). Batasnya `max_connections = 100`,
dan dalam satu menit terpakai 97/100, sehingga 93% request gagal dengan *too many clients*. Perbaikannya: kembali memakai connection pool (5–20 koneksi).

**B8. (S4) Apa itu temp file dan kenapa laporan jadi berat?**
Saat mengurutkan atau mengelompokkan data, PostgreSQL memakai memori sebesar `work_mem`. Kalau tidak cukup, data ditumpahkan ke disk sebagai temp file,
yang jauh lebih lambat. Skenario ini memakai `work_mem` 64 kB untuk merekap IPK 1,9 juta nilai: temp +1,8 GB dan laporan p95 11 detik.
Perbaikannya: baca dari materialized view yang sudah dihitung, dengan `work_mem` 8 MB, sehingga ±0,2 detik tanpa temp file.

**B9. (S5) Apa bahayanya transaksi yang dibiarkan terbuka?**
Kunci yang dipegang tidak dilepas, sehingga proses lain menunggu (bayar tagihan menjadi 504). Selain itu, autovacuum tidak bisa membersihkan
baris mati yang lebih baru dari transaksi itu. Perbaikannya: `idle_in_transaction_session_timeout = 30s`, sehingga database memutus sesi yang diam.

**B10. (S6) Bagaimana deadlock terjadi dan diperbaiki?**
Satu mahasiswa pindah kelas A→B (mengunci A lalu B), mahasiswa lain B→A (mengunci B lalu A), sehingga keduanya saling menunggu.
PostgreSQL mendeteksinya setelah `deadlock_timeout` 1 detik dan membatalkan salah satunya (error 40P01).
Perbaikannya: selalu mengunci baris dengan urutan yang sama (`ORDER BY id FOR UPDATE`), sehingga lingkaran saling tunggu tidak mungkin terbentuk.

**B11. (S7) Apa itu table bloat?**
UPDATE di PostgreSQL tidak menimpa baris lama; baris lama ditandai mati (dead tuple) dan dibersihkan autovacuum.
Skenario ini mematikan autovacuum di tabel nilai lalu meng-UPDATE massal: dead tuple 33% dan tabel membengkak dari 264 MB menjadi 401 MB.
Perbaikannya: autovacuum agresif per tabel ditambah VACUUM (ANALYZE).

**B12. Apakah skenario aman dimatikan lagi?**
Ya. OFF mengembalikan semuanya: index dibuat ulang, autovacuum dinyalakan, worker dihentikan, koneksi bocor ditutup.
`POST /admin/reset` mematikan semua skenario sekaligus.

---

## C. Monitoring & alert (pilar 2)

**C1. Metrik apa saja yang dipantau?**
Dari database (lewat postgres-exporter): koneksi, lock wait, umur transaksi, deadlock, temp file, dead tuple, cache hit, dan statistik query.
Dari server (node-exporter): CPU, memori, dan disk. Dari aplikasi (`/metrics`): latensi per endpoint, status pool, dan status skenario.

**C2. Ada berapa alert rule dan apa saja?**
Ada 11 rule: QueryLatencyHigh (> 500 ms, 1m), ConnectionsHigh (> 80%, 1m), LockWaitsHigh (> 5 sesi, 1m), LongTransaction (> 60 s),
DeadlockDetected (> 0 dalam 5m), TempFilesHigh (> 100 MB / 2m), CpuHigh (> 85%, 2m), DeadTupleRatioHigh (> 20%, 1m), CacheHitLow (< 95%, 5m),
PostgresExporterDown, dan PostgresUnreachable.

**C3. Apa fungsi `for: 1m` pada rule?**
Kondisi harus bertahan 1 menit sebelum alert dikirim; sebelum itu statusnya *Pending*. Tujuannya menghindari alarm palsu dari lonjakan sesaat.
Deadlock memakai `for: 0s` karena satu deadlock saja sudah berarti ada bug.

**C4. Bagaimana menentukan ambang (threshold)?**
Dari kondisi normal hasil baseline dan praktik umum. Contohnya: query normal ±75 ms, jadi 500 ms jelas abnormal; koneksi normal ±21/100,
jadi 80% berarti hampir habis; dead tuple di atas 20% adalah titik umum autovacuum dianggap tertinggal.

**C5. Kenapa alert dikirim ke Telegram?**
Tim langsung menerima notifikasi di HP tanpa harus membuka dashboard. Kontak yang sama juga mengirim ke webhook agen,
sehingga satu alert memicu dua hal sekaligus: pemberitahuan ke manusia dan pemeriksaan otomatis.

**C6. Bagaimana mencegah Telegram dibanjiri pesan?**
Grafana mengelompokkan alert berdasarkan `alertname` dan `scenario`, menunggu 10 detik sebelum mengirim, dan hanya mengulang setiap 1 jam
bila alert masih menyala. Agen juga tidak mengirim resume baru untuk kiriman ulang.

**C7. Apa saja dashboard-nya?**
Ada 3 dashboard: **DB overview** (kondisi umum database), **Scenarios** (metrik per skenario plus anotasi ON/FIX/OFF), dan **Slow query trend** (tren query terlambat).

**C8. Selain metrik, apa yang dicatat PostgreSQL?**
Log query di atas 500 ms, rencana eksekusi query di atas 1 detik (`auto_explain`), lock wait di atas 1 detik, deadlock, temp file, autovacuum, dan checkpoint.
Log ini menjadi bukti tambahan saat investigasi.

**C9. Kenapa alert deadlock lama pulih padahal deadlock sudah berhenti?**
Rule menghitung `increase(deadlocks[5m])`, yaitu pertambahan dalam 5 menit terakhir. Setelah perbaikan, angkanya baru kembali 0
setelah deadlock terakhir keluar dari jendela 5 menit. Ini disengaja supaya alert tidak naik-turun.

---

## D. Load test JMeter (pilar 3)

**D1. Apa yang diuji dengan JMeter?**
Ada 4 test plan: baseline (pengguna normal: login, jadwal, kelas, KRS), S1 (cari mahasiswa dan transkrip), S2 (300 user berebut satu kelas),
dan S3 (banyak user membuka aplikasi). Setiap plan dijalankan tiga mode: `off` (normal), `before` (skenario ON), dan `after` (ON + FIX).

**D2. Bagaimana memastikan before dan after sebanding?**
Setiap plan memanggil `/admin/reset` dan mereset `pg_stat_statements` di awal (setUp), serta mengatur skenario sendiri, sehingga kondisi awal selalu sama.
Parameter beban (jumlah user, durasi, ramp-up) juga sama untuk before dan after.

**D3. Metrik apa yang dilaporkan?**
Jumlah request, persentase error, rata-rata, p95, p99, dan throughput (request per detik). Hasilnya ditambahkan ke `results/summary.csv`,
dan setiap run punya laporan HTML bawaan JMeter.

**D4. Kenapa pakai p95, bukan rata-rata saja?**
Rata-rata menyembunyikan pengguna yang paling menderita. p95 artinya 95% request lebih cepat dari angka ini; itulah yang dirasakan
sebagian besar pengguna saat sistem lambat. Contoh S1: rata-rata 3.813 ms, tapi p95 mencapai 8.805 ms.

**D5. Apa yang dihitung sebagai error?**
HTTP 5xx (503 pool penuh, 504 query timeout), koneksi gagal, timeout respons 20 detik, dan assertion yang tidak lolos.
Response timeout dipasang supaya request yang macet tercatat sebagai error, bukan membuat test menggantung.

**D6. Kenapa JMeter hanya untuk skenario 1–3?**
Skenario 1–3 adalah masalah yang dipicu banyak pengguna, sehingga cocok disimulasikan dengan load test.
Skenario 4–7 berasal dari proses internal (laporan, job, autovacuum), jadi dipicu worker di dalam aplikasi. Dampaknya tetap diukur lewat monitoring.

**D7. Apa itu ramp-up?**
Waktu untuk menaikkan jumlah user secara bertahap sampai target. Ini menghindari semua user masuk di detik yang sama,
yang tidak realistis dan bisa mengacaukan hasil pengukuran.

---

## E. Agen (pilar 4)

**E1. Agennya dibuat dengan apa? Apakah AI?**
Agen adalah program Python (FastAPI) dengan dua lapis. Lapis pertama berbasis aturan: membaca tabel sistem PostgreSQL,
mencocokkan gejala dengan 10 kategori diagnosis, dan menentukan tindakan aman. Lapis kedua adalah LLM (Claude, model `claude-opus-5-5`)
yang membaca snapshot yang sama lalu menulis analisis akar masalah, bukti, rekomendasi, dan penilaian atas tindakan agen.
Resume dikirim lewat Telegram Bot API, maksimal 1.800 karakter.

**E2. Kalau ada LLM, kenapa tindakannya tetap berbasis aturan?**
LLM bisa keliru, sedangkan memutus sesi di database tidak bisa dibatalkan. Karena itu LLM hanya menganalisis dan tidak diberi alat apa pun:
usulan cancel/terminate tetap dari aturan dan disaring policy (aplikasi yang dilindungi, verifikasi ulang, dry-run).
Kalau LLM gagal (tanpa internet, tanpa kunci API, timeout), agen otomatis memakai diagnosis berbasis aturan.
Laporan Markdown menyimpan keduanya sebagai pembanding. Satu analisis butuh ±10–20 detik dan ±$0,1.
Mode diatur lewat `AGENT_ANALYSIS` (`auto`, `llm`, atau `rule`).

**E3. Bagaimana agen tahu ada masalah?**
Grafana mengirim alert ke webhook agen (`http://agent:8080/webhook`). Label `scenario` dan `category` pada alert menentukan jenis diagnosis yang dijalankan.

**E4. Apa yang diperiksa agen?**
`pg_stat_activity` (sesi dan statusnya), `pg_locks` (siapa menunggu siapa, root blocker), `pg_stat_statements` (query terlambat),
`EXPLAIN` (rencana eksekusi, misalnya Seq Scan), `pg_stat_user_tables` (dead tuple), dan statistik database (deadlock, temp file, cache hit).

**E5. Apa saja kategori diagnosisnya?**
Ada 10: lock, connection, transaction, slow_query, temp_file, resource (CPU), bloat, deadlock, cache, dan availability (database atau exporter tidak terjangkau).

**E6. Tindakan apa yang bisa dilakukan agen?**
Dua jenis: *cancel* (`pg_cancel_backend`, membatalkan query tapi sesi tetap hidup) dan *terminate* (`pg_terminate_backend`, memutus sesi).
Tindakan hanya untuk sesi yang ada di whitelist. Untuk masalah lain (index, vacuum), agen memberi rekomendasi berisi perintah SQL.

**E7. Bagaimana mencegah agen memutus sesi yang salah?**
Ada empat lapis pengaman.
1. **Whitelist per `application_name`**: hanya `siakad-api-leaky` dan `siakad-job-rekonsiliasi-*` yang boleh di-terminate; pool normal `siakad-api` hanya boleh di-cancel; aplikasi tak dikenal tidak pernah disentuh.
2. **Role dilindungi**: postgres, monitor, dan agent.
3. **Verifikasi ulang** tepat sebelum bertindak: status dan umur sesi harus masih sama.
4. **Dry-run** sebagai bawaan.

**E8. Apa itu dry-run?**
Dengan `AGENT_DRY_RUN=true` (bawaan), agen hanya mencatat rencana tindakannya tanpa menjalankannya. Ini cara aman memperkenalkan agen:
tim melihat dulu apa yang akan dilakukan agen, lalu mengaktifkan eksekusi nyata setelah yakin.

**E9. Kenapa agen tidak otomatis membuat index pada kasus slow query?**
Membuat index mengubah skema, memakai disk dan CPU, dan pada tabel besar bisa berlangsung lama. Itu keputusan manusia.
Agen memberikan perintah yang siap dijalankan (`CREATE INDEX CONCURRENTLY …`), sedangkan tindakan otomatis dibatasi pada hal yang aman dan cepat pulih.

**E10. Apa isi resume report?**
🔴 saat insiden: alert dan nilainya, akar masalah plus tingkat keyakinan, maksimal 5 bukti, tindakan agen (dry-run/eksekusi), 3 rekomendasi, dan kondisi database.
✅ saat pulih: durasi insiden dan metrik sebelum → sesudah. Laporan lengkapnya disimpan sebagai Markdown dan bisa dibuka di `/incidents/<id>/report`.

**E11. Bagaimana jika Grafana mengirim alert yang sama berkali-kali?**
Agen mengenali alert dari *fingerprint*-nya. Kiriman ulang dicatat sebagai *repeat*, tanpa snapshot baru dan tanpa resume baru,
sehingga Telegram tidak dibanjiri.

**E12. Bagaimana jika Telegram gagal atau agen mati?**
Kirim ke Telegram dicoba ulang hingga 3 kali (timeout atau 429); kegagalan dicatat tanpa menghentikan proses insiden, dan resume bisa dikirim ulang lewat endpoint.
Kalau agen mati, alert Grafana tetap sampai ke Telegram, karena keduanya dikirim terpisah. Insiden tersimpan di volume, sehingga tidak hilang saat agen restart.

**E13. Hak akses apa yang dimiliki agen di database?**
Role `agent` hanya memiliki `pg_monitor` (membaca statistik) dan `pg_signal_backend` (cancel/terminate). Agen tidak bisa membaca atau mengubah data mahasiswa,
dan setiap query agen dibatasi `statement_timeout` 5 detik.

---

## F. Konsep database yang sering ditanyakan

**F1. Apa bedanya lock wait dan deadlock?**
Lock wait: A menunggu B melepas kunci, dan suatu saat pasti selesai. Deadlock: A menunggu B, dan B menunggu A, sehingga tidak akan pernah selesai sendiri.
PostgreSQL mendeteksi deadlock lalu membatalkan salah satu transaksi.

**F2. Apa bedanya cancel dan terminate?**
Cancel membatalkan query yang sedang berjalan, tapi koneksinya tetap hidup. Terminate memutus koneksi sepenuhnya.
Sesi *idle in transaction* tidak sedang menjalankan query, sehingga hanya bisa dibereskan dengan terminate.

**F3. Apa itu connection pool?**
Sekumpulan koneksi yang dibuka sekali di awal lalu dipakai bergantian. Membuka koneksi baru itu mahal, dan jumlah koneksi database terbatas.
Aplikasi SIAKAD memakai pool 5–20 koneksi; request yang menunggu lebih dari 10 detik mendapat 503.

**F4. Apa itu MVCC dan hubungannya dengan dead tuple?**
MVCC (Multi-Version Concurrency Control) membuat pembaca tidak perlu menunggu penulis: UPDATE membuat versi baris baru, dan versi lama tetap ada
untuk transaksi yang masih membacanya. Versi lama yang tidak dibutuhkan lagi menjadi dead tuple, lalu dibersihkan VACUUM.

**F5. Apa itu `pg_stat_statements`?**
Ekstensi yang mencatat statistik setiap pola query: berapa kali dipanggil, total waktu, rata-rata, dan blok yang dibaca.
Dari sini kita tahu query mana yang paling membebani database.

**F6. Apa itu EXPLAIN?**
Perintah yang menampilkan rencana eksekusi query: apakah memakai index atau membaca seluruh tabel (Seq Scan), urutan join, dan perkiraan biaya.
Agen memakai EXPLAIN untuk membuktikan penyebab query lambat.

**F7. Apa itu cache hit ratio?**
Persentase data yang dibaca dari memori (`shared_buffers`) dibanding dari disk. Normalnya di atas 99%.
Saat skenario 1, Seq Scan membaca jutaan blok dari disk sehingga turun ke ±85%, dan alert CacheHitLow ikut menyala.

**F8. Kenapa `CREATE INDEX CONCURRENTLY`?**
`CREATE INDEX` biasa mengunci tabel dari penulisan selama index dibangun. Versi `CONCURRENTLY` lebih lambat, tapi tabel tetap bisa dipakai,
sehingga aman untuk sistem yang sedang berjalan.

**F9. Apa itu materialized view?**
Hasil query yang disimpan seperti tabel. Laporan IPK cukup membaca hasil yang sudah dihitung, alih-alih menghitung ulang 1,9 juta baris setiap kali.
Kelemahannya: data bisa tertinggal sampai di-REFRESH, sehingga cocok untuk laporan yang tidak harus real-time.

**F10. Kenapa index tidak dipasang di semua kolom?**
Setiap index memperlambat penulisan, karena INSERT/UPDATE/DELETE harus memperbarui semua index di tabel itu, dan index memakan disk serta memori.
Index dibuat hanya untuk kolom yang sering dipakai mencari.

---

## G. Pertanyaan menjebak & kritis

**G1. Kenapa tidak menaikkan `max_connections` saja untuk skenario 3?**
Itu hanya menunda masalah. Setiap koneksi PostgreSQL adalah proses tersendiri yang memakan memori, sehingga ribuan koneksi justru memperlambat server.
Akar masalahnya adalah koneksi bocor, dan solusinya pool atau PgBouncer.

**G2. Apakah skenario ini realistis?**
Ya, ketujuhnya adalah penyebab umum insiden database di dunia nyata: lupa index setelah migrasi, logika kunci yang buruk, kebocoran koneksi,
laporan berat di jam sibuk, transaksi yang memanggil API luar, urutan kunci yang tidak konsisten, dan autovacuum yang tertinggal.

**G3. Bagaimana kalau ada alarm palsu (false positive)?**
`for` pada rule mencegah alarm dari lonjakan sesaat. Kami juga menemukan satu kasus nyata: setelah Docker mati tidak bersih, statistik `n_live_tup` hilang
sehingga DeadTupleRatioHigh salah menyala. Solusinya `ANALYZE`, yang kini dijalankan otomatis oleh script uji. Rule-nya juga bisa diperbaiki
dengan memakai ukuran tabel dari `pg_class`.

**G4. Bagaimana kalau agen salah diagnosis?**
Setiap diagnosis menyertakan tingkat keyakinan (tinggi/sedang/rendah) dan bukti mentahnya, sehingga manusia bisa memeriksa.
Tindakan otomatis hanya pada sesi di whitelist dengan verifikasi ulang, jadi diagnosis yang salah tidak berujung pada tindakan berbahaya.

**G5. Apakah sistem ini siap untuk produksi?**
Arsitekturnya bisa dipakai, tapi beberapa hal perlu disesuaikan: password dan token tidak memakai bawaan, port Grafana/Prometheus/agen
sudah hanya terbuka di localhost, alert perlu dikalibrasi dengan data produksi, dan agen sebaiknya dimulai dalam mode dry-run.

**G6. Apa kelemahan project ini?**
Jujur saja: test plan JMeter baru untuk 3 skenario, tindakan agen berbasis aturan sehingga hanya menangani pola yang sudah ditulis (analisis LLM butuh internet dan berbayar),
dan semuanya berjalan di satu mesin (database, aplikasi, dan load generator berbagi CPU), sehingga angka absolutnya dipengaruhi laptop.

**G7. Kenapa alert dikirim dua kali ke Telegram (dari Grafana dan agen)?**
Fungsinya berbeda. Pesan Grafana adalah peringatan cepat ("ada masalah"). Resume agen datang beberapa detik kemudian dan menjawab "kenapa, buktinya apa, dan harus apa".
Kalau agen mati, peringatan Grafana tetap sampai.

**G8. Bagaimana jika dua skenario terjadi bersamaan?**
Setiap alert menjadi insiden terpisah dengan diagnosisnya sendiri. Gejalanya bisa saling memengaruhi; misalnya koneksi habis membuat query lain ikut gagal.
Karena itu pengujian dilakukan satu per satu, dan resume mencantumkan kondisi database secara menyeluruh untuk membantu membedakannya.

**G9. Bagaimana mengembangkan project ini selanjutnya?**
Laporan harian terjadwal (rangkuman insiden per hari), test plan JMeter untuk skenario 4–7, PgBouncer sebagai pool di depan database,
dan LLM untuk merangkum resume dalam bahasa yang lebih natural.

**G10. Siapa mengerjakan apa?**
*(Isi sesuai pembagian tim.)*

---

## Angka penting untuk dihafal

| Skenario | Normal | Rusak (before) | Setelah FIX (after) |
|---|---|---|---|
| 1 Index hilang | avg 75 ms | avg 3.813 ms, p95 8.805 ms | avg 54 ms |
| 2 War KRS | lock wait 1 | lock wait 19, 66% request gagal | lock wait 6, 0 error |
| 3 Koneksi habis | 21 koneksi | 97/100, 93% request gagal | 21 koneksi, 0 error |
| 4 Laporan berat | temp +41 MB | temp +1,8 GB, p95 11 s | ±0,2 s tanpa temp file |
| 5 Transaksi lama | – | transaksi 77 s+, bayar → 504 | diputus pada 30 s |
| 6 Deadlock | 0 | +14 deadlock / 10 s | 0 |
| 7 Table bloat | dead 0%, 264 MB | dead 33%, 401 MB | dead 0% |

| Konfigurasi | Nilai |
|---|---|
| Data | 50 rb mahasiswa, ±2,1 jt KRS, ±1,9 jt nilai |
| `max_connections` / pool aplikasi | 100 / 5–20 |
| `shared_buffers` / `work_mem` | 256 MB / 4 MB |
| Scrape & evaluasi alert | 10 detik |
| Alert masuk setelah masalah | ±1–1,5 mnt (`for: 1m`), ±7–30 dtk (deadlock, temp file) |
| Resume agen setelah alert | 2–15 detik |
| Tes otomatis agen | 69 lulus |
