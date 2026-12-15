# Agen follow-up (tim C)

Alur lengkap, kebijakan, dan rencana tahap ada di [ALUR.md](ALUR.md). Agen ini program Python; akar masalah dicari oleh LLM (Claude), tindakan dibatasi kebijakan di kode:

1. menerima alert Grafana di `/webhook`,
2. mengambil **snapshot** PostgreSQL (sesi, lock, query teratas, tabel),
3. meminta LLM membuat **diagnosis**: LLM memeriksa database sendiri lewat alat baca (sesi, lock, query teratas, `EXPLAIN`, tabel, index, pengaturan),
4. melakukan **tindakan aman** (cancel/terminate sesi) atau, secara bawaan, hanya **mencatat rencananya** (dry-run),
5. mengirim **resume report** ke grup Telegram (ringkasan, akar masalah, tindakan, rekomendasi) dan menyimpannya sebagai Markdown,
   sekali saat insiden dibuka dan sekali saat pulih (dengan perbandingan kondisi sebelum vs sesudah).

Laporan harian terjadwal belum ada.

```
agent/
├── siakad_agent/
│   ├── main.py        FastAPI: /webhook, /incidents, /health, /health/db, /debug/snapshot, /debug/diagnose
│   ├── llm.py         loop diagnosis LLM
│   ├── tools.py       alat baca database untuk LLM + penyaring usulan tindakan
│   ├── alerts.py      membaca payload webhook Grafana
│   ├── processor.py   alur: deduplikasi -> snapshot -> diagnosis -> tindakan -> catat insiden
│   ├── snapshot.py    query snapshot
│   ├── policy.py      kebijakan: sesi mana yang boleh dihentikan
│   ├── actions.py     eksekusi dengan verifikasi ulang, dry-run, log audit
│   ├── report.py      resume report: teks Telegram + Markdown (firing & resolved)
│   ├── notify.py      kirim ke Telegram Bot API (tanpa dependensi tambahan)
│   ├── store.py       insiden sebagai file JSON (volume agent-data)
│   └── config.py      pengaturan dari environment
├── samples/           contoh payload Grafana
├── tests/             pytest
├── ALUR.md            diagram alur, alat LLM, aturan keselamatan
└── Dockerfile
db/init/03_agent_role.sh          role `agent` (snapshot + tindakan)
db/init/04_agent_reader_role.sh   role `agent_reader` (baca saja, dipakai alat LLM)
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
MSYS_NO_PATHCONV=1 docker compose exec db bash /docker-entrypoint-initdb.d/04_agent_reader_role.sh   # sekali saja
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

**Diagnosisnya dibuat LLM dari kondisi database saat itu**, jadi tanpa masalah yang sedang terjadi hasilnya "tidak ada masalah aktif".
Untuk melihat diagnosis sungguhan, picu skenario (Uji 2).

## Uji 2: skenario sungguhan

Pantau dengan `docker compose logs -f agent`. Nyalakan skenario lewat panel (http://localhost:8000/panel) atau API:

```bash
T="X-Admin-Token: siakad-admin"
curl -X POST localhost:8000/admin/scenario/long_transaction/on -H "$T"      # skenario 5
curl -X POST localhost:8000/admin/scenario/long_transaction/off -H "$T"     # matikan di akhir
```

Yang diharapkan (alert muncul setelah ±1 menit). Diagnosis ditulis LLM, jadi kalimatnya berbeda tiap kali; tindakan hanya
wajar pada skenario 3 (`siakad-api-leaky`) dan 5 (`siakad-job-rekonsiliasi-N`).

Semua skenario sekaligus: `python scripts/uji_skenario.py`.

Tanpa menunggu alert, kondisi **saat ini** bisa dianalisis kapan saja (selalu dry-run, tidak membuat insiden):

```bash
curl -X POST "http://localhost:8080/debug/diagnose"
curl -X POST "http://localhost:8080/debug/diagnose?keluhan=KRS%20lambat"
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

## Diagnosis oleh LLM (Claude)

LLM hanya menerima gejala alert (nama, severity, ringkasan, nilai). Label `scenario`/`category` tidak dikirim dan tabel `chaos_*`
disembunyikan, supaya LLM tidak diberi kunci jawaban. Ia lalu memanggil alat di [tools.py](siakad_agent/tools.py) sampai cukup yakin,
dan menjawab dalam JSON: judul, akar masalah, keyakinan, bukti, rekomendasi, dan usulan tindakan.

| Variabel | Bawaan | Arti |
|---|---|---|
| `ANTHROPIC_API_KEY` | kosong | kunci Claude API; jangan di-commit |
| `AGENT_ANALYSIS` | `auto` | `off` = tanpa LLM (tidak ada diagnosis dan tidak ada tindakan) |
| `AGENT_LLM_MODEL` | `claude-opus-5-5` | model |
| `AGENT_LLM_EFFORT` | `medium` | kedalaman berpikir (`low`/`medium`/`high`) |
| `AGENT_LLM_TIMEOUT_S` | `60` | batas waktu per panggilan API |
| `AGENT_LLM_DEADLINE_S` | `90` | batas waktu satu diagnosis |
| `AGENT_LLM_MAX_TOOL_CALLS` | `8` | batas panggilan alat per diagnosis |

Aturan keamanan:
- Alat tidak menerima SQL dari LLM, dan koneksinya memakai role `agent_reader` (baca saja, tidak bisa menghentikan sesi).
- Usulan cancel/terminate diperiksa [policy.py](siakad_agent/policy.py), umur minimum sesi, lalu diverifikasi ulang sebelum dijalankan.
- Bila LLM gagal (tanpa kunci, jaringan, timeout, penolakan, JSON rusak), insiden ditandai **Diagnosis gagal** tanpa tindakan.
  Tidak ada diagnosis cadangan.
- Literal di teks query disamarkan sebelum dikirim. Nama tabel, nama aplikasi, dan angka statistik tetap terkirim; di produksi perlu persetujuan.
- Kunci dibaca SDK dari environment dan tidak pernah ditulis ke log. Tes memblokir panggilan API sungguhan.

## Tes otomatis

```bash
cd agent
pip install -r requirements-dev.txt
pytest                                                                 # tes tanpa database
AGENT_TEST_DSN=postgresql://agent:agent@localhost:5432/siakad pytest  # + tes terhadap PostgreSQL nyata
```

Tes tidak pernah mengirim pesan sungguhan ke Telegram (`tests/conftest.py` mengganti pengirimnya), walau `.env` berisi token.

Tes database membuat sesi korban berlabel `siakad-*` dan tabel sementara (`agent_test_lock`) lalu menghapusnya; jalankan saat tidak ada skenario aktif.
## Status verifikasi

Diuji di Docker (PostgreSQL 16, alert sungguhan dari Grafana, `claude-opus-5-5`, dry-run):

- 65 tes otomatis lolos, termasuk yang memakai database nyata.
- `scripts/uji_skenario.py`: ketujuh skenario sampai alert, diagnosis, resume Telegram, dan pulih.
- Satu diagnosis 10–20 detik, rata-rata ±20 ribu token masuk dan ±1 ribu keluar (±$0,1).

Perilaku yang perlu diketahui:

- Pada skenario 5 LLM **tidak mengusulkan tindakan** selama belum ada sesi yang terblokir.
- Pada skenario 2 LLM pernah mengusulkan `terminate` pada sesi `siakad-api`; ditolak policy.

**Belum diuji:** eksekusi nyata (`AGENT_DRY_RUN=false`) lewat alur alert.
