# Agen follow-up (tim C)

Alur lengkap, kebijakan, dan rencana tahap ada di [ALUR.md](ALUR.md). Agen ini program Python berbasis aturan (tanpa AI/LLM):

1. menerima alert Grafana di `/webhook`,
2. mengambil **snapshot** PostgreSQL (sesi, lock, query teratas, tabel),
3. membuat **diagnosis** untuk 10 kategori alert (lock, connection, transaction, slow_query, temp_file, resource, bloat, deadlock, cache, availability), termasuk `EXPLAIN` untuk slow query,
4. melakukan **tindakan aman** (cancel/terminate sesi) atau, secara bawaan, hanya **mencatat rencananya** (dry-run),
5. mengirim **resume report** ke grup Telegram (ringkasan, akar masalah, tindakan, rekomendasi) dan menyimpannya sebagai Markdown,
   sekali saat insiden dibuka dan sekali saat pulih (dengan perbandingan kondisi sebelum vs sesudah).

Laporan harian terjadwal belum ada.

```
agent/
├── siakad_agent/
│   ├── main.py        FastAPI: /webhook, /incidents, /health, /health/db, /debug/snapshot, /debug/diagnose
│   ├── alerts.py      membaca payload webhook Grafana
│   ├── processor.py   alur: deduplikasi -> snapshot -> diagnosis -> tindakan -> catat insiden
│   ├── snapshot.py    query snapshot
│   ├── diagnosis.py   diagnosis semua kategori (fungsi murni)
│   ├── plans.py       pengurai keluaran EXPLAIN
│   ├── policy.py      kebijakan: sesi mana yang boleh dihentikan
│   ├── actions.py     eksekusi dengan verifikasi ulang, dry-run, log audit
│   ├── report.py      resume report: teks Telegram + Markdown (firing & resolved)
│   ├── notify.py      kirim ke Telegram Bot API (tanpa dependensi tambahan)
│   ├── store.py       insiden sebagai file JSON (volume agent-data)
│   └── config.py      pengaturan dari environment
├── samples/           contoh payload Grafana
├── tests/             pytest
├── ALUR.md            diagram alur, tabel kategori, aturan keselamatan
└── Dockerfile
db/init/03_agent_role.sh   membuat role `agent` di PostgreSQL
```

## Perubahan di luar folder `agent/`

`docker-compose.yml` dan `.env.example` di paket ini sudah memuatnya. Bila rekan tim sudah mengubah file itu, terapkan manual:

1. service `db`, `environment`: `AGENT_DB_PASSWORD: ${AGENT_DB_PASSWORD:-agent}`
2. service `db`, `command`: `-c` `reserved_connections=2` (agen tetap bisa konek saat koneksi penuh; koneksi aplikasi maksimal 95, bukan 97)
3. service baru `agent` dan volume `agent-data`
4. service `agent`, `environment`: `AGENT_DRY_RUN: ${AGENT_DRY_RUN:-true}` **(baru)**
5. `.env.example`: `AGENT_DB_PASSWORD=agent` dan `AGENT_DRY_RUN=true`

## Menjalankan

Dari root repo. Di **Git Bash** awali perintah `docker compose exec` yang memakai path berawalan `/` dengan `MSYS_NO_PATHCONV=1`.

```bash
docker compose up -d db
MSYS_NO_PATHCONV=1 docker compose exec db bash /docker-entrypoint-initdb.d/03_agent_role.sh   # sekali saja
docker compose up -d --build agent
curl http://localhost:8080/health/db       # "ok": true, semua hak true
curl http://localhost:8080/health          # "dry_run": true
```

Bila agen sudah pernah dijalankan, `--build` cukup mengganti kodenya; insiden lama tetap ada di volume `agent-data`.

## Uji 1: tanpa Grafana (payload contoh)

```bash
curl -X POST http://localhost:8080/webhook -H "Content-Type: application/json" -d @agent/samples/lock_waits_firing.json
docker compose logs agent --tail 40
```

Contoh lain: `connection_firing.json`, `transaction_firing.json`, `slow_query_firing.json`, `bloat_firing.json`, `deadlock_firing.json`, `heavy_report_firing.json` (dua alert sekaligus).
Setelah selesai, tutup insidennya dengan `lock_waits_resolved.json` (pasangan `firing`/`resolved` dikenali lewat fingerprint `sample-lock-0001`).
Fingerprint contoh sengaja berbeda dari alert asli Grafana supaya tidak saling mengganggu.

Payload contoh hanya membawa kategori; **diagnosisnya dihitung dari kondisi database saat itu**. Tanpa masalah yang sedang terjadi hasilnya
"Tidak ada antrean lock / transaksi melewati ambang". Untuk melihat diagnosis sungguhan, picu skenario (Uji 2).

## Uji 2: skenario sungguhan

Pantau dengan `docker compose logs -f agent`. Nyalakan skenario lewat panel (http://localhost:8000/panel) atau API:

```bash
T="X-Admin-Token: siakad-admin"
curl -X POST localhost:8000/admin/scenario/long_transaction/on -H "$T"      # skenario 5
curl -X POST localhost:8000/admin/scenario/long_transaction/off -H "$T"     # matikan di akhir
```

Yang diharapkan (alert muncul setelah ±1 menit):

| Skenario | Alert | Diagnosis agen | Tindakan |
|---|---|---|---|
| 5 `long_transaction` | LongTransaction | transaksi panjang oleh `siakad-job-rekonsiliasi-N`, mengunci `pembayaran`, menahan sesi lain | `terminate` job (dry-run: "AKAN") |
| 3 `connection_exhaustion` | ConnectionsHigh | kebocoran koneksi: banyak `idle in transaction` dari `siakad-api-leaky` | `terminate` sesi bocor yang diam ≥ 20 dtk |
| 2 `krs_war` | LockWaitsHigh | **kontensi lock** pada tabel `kelas`; pemegang lock berganti-ganti | **tidak ada** (menghentikan pemegang tidak mengurangi antrean); saran: UPDATE atomik |
| 1 `missing_index` | QueryLatencyHigh | Seq Scan pada `mahasiswa`/`krs`/`nilai`, kolom filter tanpa index | tidak ada; saran `CREATE INDEX CONCURRENTLY ...` |
| 4 `heavy_report` | TempFilesHigh, CpuHigh | query rekap IPK menulis temp file besar ke disk (melebihi `work_mem`) | tidak ada; saran materialized view |
| 6 `deadlock` | DeadlockDetected | pola `FOR UPDATE ... ANY` pada `kelas` | tidak ada; saran urutan kunci konsisten |
| 7 `table_bloat` | DeadTupleRatioHigh | tabel `nilai`, autovacuum dimatikan, UPDATE massal | tidak ada; saran `RESET (autovacuum_enabled)` + `VACUUM (ANALYZE)` |

Hanya skenario 3 dan 5 yang berujung tindakan (menghentikan sesi). Pada skenario 2 *memang tidak ada tindakan*: agen sengaja membedakan antrean akibat kontensi dari sesi yang macet. Skenario 1, 4, 6, 7 berujung rekomendasi.

Tanpa menunggu alert, kondisi **saat ini** bisa dianalisis kapan saja (selalu dry-run, tidak membuat insiden):

```bash
curl -X POST "http://localhost:8080/debug/diagnose"                    # ketiga kategori
curl -X POST "http://localhost:8080/debug/diagnose?category=lock"
```

Hasil lengkap insiden: `curl http://localhost:8080/incidents` dan `/incidents/<id>` (snapshot, diagnosis, tindakan).
Log audit tindakan: file `actions.jsonl` di volume `agent-data` (`docker compose exec agent cat /data/actions.jsonl`).

## Menyalakan eksekusi nyata

Bawaan agen hanya **mencatat** (`[dry_run] ... AKAN terminate pid ...`). Setelah tim menyepakati kebijakan di ALUR.md:

```bash
# di .env:
AGENT_DRY_RUN=false
docker compose up -d agent          # buat ulang container agar env terbaca
curl http://localhost:8080/health   # "dry_run": false
```

Agen hanya menghentikan sesi yang diizinkan [policy.py](siakad_agent/policy.py) (mis. `siakad-api-leaky`, `siakad-job-rekonsiliasi-N`), setelah memverifikasi ulang
bahwa sesinya masih sama. Sesi `siakad-api`, `siakad-chaos-admin`, dan `siakad-panel-status` tidak disentuh. Untuk kembali aman: `AGENT_DRY_RUN=true`.

Ambang dapat diubah lewat environment (bawaan): `AGENT_LOCK_ROOT_MIN_AGE_S=30`, `AGENT_CONN_IDLE_MIN_AGE_S=20`, `AGENT_TX_MAX_AGE_S=60`, `AGENT_MAX_ACTIONS=100`.

## Resume report ke Telegram

Agen memakai **bot dan grup yang sama** dengan alert Grafana (`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` di `.env`).
Grafana mengirim notifikasi singkat "alert menyala"; agen menyusul dengan resume: akar masalah, bukti, tindakan, rekomendasi.

| Kapan | Isi pesan |
|---|---|
| insiden baru (setelah diagnosis & tindakan) | 🔴 RESUME INSIDEN: skenario, nilai alert, akar masalah + keyakinan, ≤ 5 bukti, tindakan agen (dry-run/eksekusi), ≤ 3 rekomendasi, kondisi DB saat alert |
| alert pulih | ✅ PULIH: durasi insiden, akar masalah, metrik **sebelum → sesudah** (yang berubah saja), tindak lanjut permanen |
| kiriman ulang Grafana (repeat) | tidak ada pesan baru |

Laporan lengkap (semua bukti, semua tindakan, tabel sebelum/sesudah, query terlambat) disimpan sebagai Markdown di volume `agent-data`
(`/data/reports/<id>-firing.md`, `<id>-resolved.md`).

```bash
# 1. isi TELEGRAM_BOT_TOKEN dan TELEGRAM_CHAT_ID di .env (lihat .env.example), lalu:
docker compose up -d agent                                       # buat ulang container agar env terbaca
curl localhost:8080/health                                       # "telegram_report": true
curl -X POST localhost:8080/debug/telegram-test                  # pesan uji muncul di grup

curl localhost:8080/incidents                                    # kolom "reports": {"firing": true, ...}
curl localhost:8080/incidents/<id>/report                        # Markdown lengkap
curl -X POST localhost:8080/incidents/<id>/report/send           # kirim ulang ke grup
```

Pesan dikirim sebagai teks polos (karakter di query SQL tidak merusak format), maksimal 1.800 karakter: bila lebih, jumlah bukti/rekomendasi dan panjang tiap butir dikurangi bertahap.
Gagal kirim (token salah, bot dikeluarkan dari grup, jaringan) hanya dicatat di log dan di `reports.<fase>.telegram.detail`;
insiden, diagnosis, dan tindakan tetap berjalan. Token tidak pernah ditulis ke log. Matikan sementara dengan `AGENT_REPORT_TELEGRAM=false`.

## Analisis oleh LLM (Claude)

Setelah diagnosis aturan dan tindakan selesai, agen mengirim alert + snapshot (diringkas, maks 25 baris per bagian)
+ hasil aturan + tindakan ke Claude (`claude-opus-5-5`). Claude menjawab dalam JSON: judul, akar masalah, keyakinan, bukti,
rekomendasi, dan penilaian tindakan. Isian itu menggantikan teks diagnosis di resume; hasil aturan disimpan di
`diagnosis.rule_based` dan tampil sebagai pembanding di laporan Markdown.

| Variabel | Bawaan | Arti |
|---|---|---|
| `ANTHROPIC_API_KEY` | kosong | kunci Claude API; jangan di-commit |
| `AGENT_ANALYSIS` | `auto` | `auto` = LLM bila kunci ada; `llm` = selalu coba LLM; `rule` = tanpa LLM |
| `AGENT_LLM_MODEL` | `claude-opus-5-5` | model |
| `AGENT_LLM_EFFORT` | `medium` | kedalaman berpikir (`low`/`medium`/`high`) |
| `AGENT_LLM_TIMEOUT_S` | `60` | batas waktu per percobaan (SDK mengulang otomatis 2x) |

Aturan keamanan:
- LLM **tidak diberi alat** dan tidak bisa memicu cancel/terminate. Tindakan tetap dari aturan + policy.
- Bila LLM gagal (kunci kosong/salah, jaringan, timeout, penolakan, JSON rusak), resume memakai diagnosis aturan dan menyebut
  `analisis: rule-based (LLM gagal: ...)`.
- Kunci dibaca SDK dari environment dan tidak pernah ditulis ke log. Tes memblokir panggilan API sungguhan.
- Teks query (bisa berisi nilai seperti NIM) ikut terkirim ke Claude API. Untuk data dummy ini aman; di produksi perlu persetujuan.

Satu analisis: ±10–20 detik, ±18 ribu token masuk dan ±1,5 ribu keluar (±$0,1 dengan `claude-opus-5-5`).

## Tes otomatis

```bash
cd agent
pip install -r requirements-dev.txt
pytest                                                                 # tes tanpa database
AGENT_TEST_DSN=postgresql://agent:agent@localhost:5432/siakad pytest  # + tes terhadap PostgreSQL nyata
```

Tes tidak pernah mengirim pesan sungguhan ke Telegram (`tests/conftest.py` mengganti pengirimnya), walau `.env` berisi token.

Tes database membuat sesi korban berlabel `siakad-*` dan tabel sementara (`agent_test_lock`, `agent_test_big`, `agent_test_bloat`) lalu menghapusnya; jalankan saat tidak ada skenario aktif.
Tes slow query memanggil `pg_stat_statements_reset()` sehingga hanya jalan bila `AGENT_TEST_RESET_STATS=1` diberikan (statistik query Anda ikut ter-reset).

## Status verifikasi

Sudah diuji terhadap PostgreSQL 16 nyata: snapshot, lock bersama antrean, transaksi `idle in transaction`, koneksi penuh 95/100,
dry-run (tidak ada sesi yang berubah), eksekusi nyata (hanya sesi yang diizinkan terputus; `siakad-chaos-admin` dan `siakad-api` tetap hidup),
kontensi lock yang dikenali tanpa tindakan, `EXPLAIN` yang menemukan Seq Scan dan index yang hilang pada tabel 60 ribu baris, serta bloat dengan autovacuum dimatikan.

**Belum diuji:** build image Docker, perubahan `docker-compose.yml`, alert sungguhan dari Grafana, dan perilaku pada skenario penuh di Docker Anda
(angka ambang mungkin perlu disesuaikan setelah dicoba). Langkah "Menjalankan" dan "Uji 2" adalah verifikasinya.
