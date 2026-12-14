# Agen follow-up (tim C) — skeleton

Alur lengkap dan rencana tahap ada di [ALUR.md](ALUR.md). Skeleton ini mengerjakan tahap 0–1:
menerima alert Grafana, mengambil snapshot PostgreSQL, dan menyimpannya sebagai insiden.
Belum ada diagnosis, tindakan, maupun laporan.

```
agent/
├── siakad_agent/
│   ├── main.py        FastAPI: /webhook, /incidents, /health, /health/db, /debug/snapshot
│   ├── alerts.py      membaca payload webhook Grafana
│   ├── processor.py   alur: deduplikasi -> snapshot -> catat insiden
│   ├── snapshot.py    query snapshot (sesi, lock, pg_stat_statements, tabel)
│   ├── store.py       insiden disimpan sebagai file JSON (volume agent-data)
│   └── config.py      pengaturan dari environment
├── samples/           contoh payload Grafana (firing, resolved, 2 alert sekaligus)
├── tests/             pytest
├── ALUR.md            diagram alur + rencana
├── Dockerfile
└── requirements*.txt
db/init/03_agent_role.sh   membuat role `agent` di PostgreSQL
```

## Perubahan di luar folder `agent/`

Ada empat perubahan kecil. File `docker-compose.yml` dan `.env.example` di paket ini sudah memuatnya.
Bila rekan tim sudah mengubah file itu, jangan ditimpa; terapkan manual:

1. `docker-compose.yml`, service `db`, `environment`: tambah `AGENT_DB_PASSWORD: ${AGENT_DB_PASSWORD:-agent}`.
2. `docker-compose.yml`, service `db`, `command`: tambah `-c` `reserved_connections=2`.
3. `docker-compose.yml`: service baru `agent` dan volume `agent-data`.
4. `.env.example`: tambah `AGENT_DB_PASSWORD=agent`.

**Soal `reserved_connections=2`:** pada skenario 3 koneksi PostgreSQL habis, dan saat itu agen paling dibutuhkan.
Tanpa slot cadangan agen ikut ditolak (sudah diuji: role biasa gagal dengan "remaining connection slots are reserved"
sedangkan `agent` tetap bisa konek). Konsekuensinya koneksi aplikasi maksimal 95, bukan 97 seperti di README Tim A.
Beri tahu Tim A dan Tim B. Role `monitor` tidak saya ubah, jadi metrik exporter tetap kosong saat koneksi penuh.

## Menjalankan

Dari root repo (PowerShell atau Git Bash):

```bash
# 1. buat ulang container db agar env & setting baru terbaca (data tetap aman di volume)
docker compose up -d db

# 2. buat role agent (volume Anda sudah ada, jadi skrip init tidak jalan otomatis)
docker compose exec db bash /docker-entrypoint-initdb.d/03_agent_role.sh

# 3. build dan jalankan agen
docker compose up -d --build agent

# 4. cek
docker compose ps
curl http://localhost:8080/health/db
```

Langkah 2 cukup sekali. Pada volume baru (`docker compose down -v`) skrip itu jalan otomatis setelah seed.

`/health/db` harus mengembalikan `"ok": true` dengan `pg_monitor`, `pg_signal_backend`, dan
`pg_use_reserved_connections` bernilai `true`. Bila `ok` false, lihat pesan `error` (biasanya password atau role belum dibuat).

## Uji 1: tanpa Grafana (kirim payload contoh)

Git Bash:

```bash
curl -X POST http://localhost:8080/webhook -H "Content-Type: application/json" -d @agent/samples/lock_waits_firing.json
docker compose logs agent --tail 30
```

PowerShell:

```powershell
Invoke-RestMethod -Method Post -Uri http://localhost:8080/webhook -ContentType "application/json" -InFile agent\samples\lock_waits_firing.json
docker compose logs agent --tail 30
```

Di log akan muncul `INSIDEN BARU ...` lalu `SNAPSHOT untuk LockWaitsHigh(firing)` dengan ringkasan koneksi,
sesi per state, root blocker, dan query teratas. Kirim ulang payload yang sama: agen mencatat `repeat` dan tidak membuat insiden baru.
Kirim `lock_waits_resolved.json` untuk menutup insiden. Lihat hasilnya di http://localhost:8080/incidents
dan detail lengkap snapshot di `/incidents/<id>`.

## Uji 2: alert sungguhan dari Grafana

Contact point webhook ke `http://agent:8080/webhook` sudah disediakan Tim B, jadi tidak ada yang perlu diatur.
Picu skenario sampai alert firing (sekitar 1 menit), lalu pantau log agen:

```bash
docker compose logs -f agent          # terminal 1

T="X-Admin-Token: siakad-admin"       # terminal 2: war KRS dengan beban dari aplikasi
curl -X POST localhost:8000/admin/scenario/krs_war/on -H "$T" -H "Content-Type: application/json" -d '{"hold_ms": 500, "workers": 20}'
# ... tunggu alert LockWaitsHigh firing, lihat log agen ...
curl -X POST localhost:8000/admin/scenario/krs_war/off -H "$T"
```

Matikan skenario di akhir; agen akan menerima `resolved` dan mengambil snapshot sesudah pulih.
Skenario lain dapat dicoba dengan `python run.py run s1 --mode before -D KEEP=true` (JMeter) lalu `--mode after`.

## Tes otomatis

```bash
cd agent
pip install -r requirements-dev.txt
pytest                                                    # tes alur tanpa database
AGENT_TEST_DSN=postgresql://agent:agent@localhost:5432/siakad pytest   # plus tes terhadap PostgreSQL
```

## Status verifikasi

Sudah diuji terhadap PostgreSQL 16 nyata (lock bersama 3 sesi antre, transaksi `idle in transaction`,
koneksi penuh 95/100, dedup, resolved) dan 8 tes otomatis lolos.
**Belum diuji:** build image Docker dan perubahan `docker-compose.yml` (lingkungan pembuatan tidak punya Docker),
serta alert sungguhan dari Grafana. Langkah "Menjalankan" dan "Uji 2" di atas adalah verifikasinya.

## Menambah tahap berikutnya

Tahap diagnosis dan tindakan dipasang di `processor.process_events`, tepat setelah `store.set_snapshot`:
fungsi menerima `inc` (insiden dengan `category`) dan snapshot-nya. Tiap kategori di tabel [ALUR.md](ALUR.md)
menjadi satu modul kecil sehingga bisa dikerjakan dan diuji terpisah.
