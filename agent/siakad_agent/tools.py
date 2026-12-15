"""Alat baca database untuk diagnosis LLM, dan penyaring usulan tindakannya.

LLM tidak pernah mengirim SQL: ia hanya memilih alat dan mengisi parameternya. Koneksinya memakai role `agent_reader`
(baca saja, tanpa pg_signal_backend). Tabel kontrol simulasi (chaos_*) disembunyikan supaya LLM tidak diberi kunci jawaban.
"""
import json
import re

import psycopg
from psycopg.rows import dict_row

from . import policy
from .config import Settings, settings
from .snapshot import SECTIONS

MAX_ROWS = 25       # baris per daftar yang dikirim ke LLM
MAX_TEXT = 600      # panjang maksimum satu teks (query/rencana)
_HIDDEN_APPS = ("siakad-chaos", "siakad-panel")   # sesi alat simulasi
_HIDDEN_SQL = "chaos_"
_TEXT_KEYS = ("query", "last_query")
_DROP_KEYS = ("backend_start", "xact_start")      # identitas sesi: disimpan untuk verifikasi, tidak dikirim
_LITERAL_RE = re.compile(r"'(?:[^']|'')*'|(?<![\w$.])\d{4,}(?![\w.])")
_SELECT_RE = re.compile(r"^\s*(select|with)\b", re.I)


def mask(sql: str | None) -> str:
    """Samarkan literal di teks query (bisa berisi data mahasiswa) sebelum dikirim ke API."""
    return _LITERAL_RE.sub("?", sql or "")


def _tool(name: str, description: str, properties: dict | None = None) -> dict:
    props = properties or {}
    return {"name": name, "description": description, "strict": True,
            "input_schema": {"type": "object", "properties": props, "required": list(props), "additionalProperties": False}}


_TABLE = {"tabel": {"type": "string", "description": "nama tabel di schema public"}}

TOOLS = [
    _tool("ringkasan_database", "Angka tingkat database: koneksi terpakai/maksimum, cache hit, deadlock, temp file."),
    _tool("sesi_aktif", "Jumlah sesi per state dan aplikasi, sesi yang tidak idle, sesi idle in transaction, dan transaksi tertua."),
    _tool("pohon_lock", "Siapa memblokir siapa: pemegang lock utama, sesi yang menunggu, dan lock yang belum diberikan."),
    _tool("query_teratas", "Query teratas dari pg_stat_statements (kumulatif sejak reset terakhir).",
          {"urut": {"type": "string", "enum": ["total_waktu", "rata_rata", "blok_disk", "temp_file"]}}),
    _tool("explain_query", "Rencana eksekusi satu query (EXPLAIN GENERIC_PLAN, query tidak dijalankan). queryid dari query_teratas.",
          {"queryid": {"type": "string"}}),
    _tool("statistik_tabel", "Baris hidup/mati, vacuum dan analyze terakhir, ukuran, dan opsi autovacuum tabel-tabel public."),
    _tool("daftar_index", "Index sebuah tabel, dan materialized view yang membaca tabel itu.", _TABLE),
    _tool("pengaturan", "Parameter server yang relevan: max_connections, work_mem, shared_buffers, timeout, autovacuum."),
]

_QUERY_ORDER = {"total_waktu": "total_exec_time", "rata_rata": "mean_exec_time",
                "blok_disk": "shared_blks_read", "temp_file": "temp_blks_written"}


class Toolbox:
    """Satu koneksi baca untuk satu diagnosis. `seen` menyimpan identitas sesi yang pernah dilihat LLM."""

    def __init__(self, dsn: str | None = None, cfg: Settings = settings, connect=None):
        self.cfg = cfg
        self.dsn = dsn or cfg.reader_dsn
        self.seen: dict[int, dict] = {}
        self._connect = connect
        self._conn = None

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _db(self):
        if self._conn is None:
            self._conn = (self._connect or self._default_connect)()
        return self._conn

    def _default_connect(self):
        return psycopg.connect(
            self.dsn, connect_timeout=self.cfg.connect_timeout_s, autocommit=True, row_factory=dict_row,
            application_name="siakad-agent", client_encoding="UTF8",
            options=f"-c statement_timeout={self.cfg.statement_timeout_ms} -c lock_timeout=2000",
        )

    def run(self, name: str, args: dict) -> tuple[str, bool]:
        """Kembalikan (teks hasil, gagal?). Kegagalan dikirim ke LLM, tidak menghentikan diagnosis."""
        method = getattr(self, f"_t_{name}", None)
        if method is None:
            return f"alat tidak dikenal: {name}", True
        try:
            return json.dumps(method(**args), ensure_ascii=False, default=str), False
        except (psycopg.Error, TypeError, KeyError, ValueError) as e:
            return f"{name} gagal: {str(e).strip().splitlines()[0] if str(e) else type(e).__name__}", True

    # ------------------------------------------------------------------ util
    def _rows(self, sql: str, params=None) -> list[dict]:
        return self._db().execute(sql, params).fetchall()

    def _clean(self, rows: list[dict]) -> list[dict] | dict:
        out = []
        for r in rows:
            if str(r.get("application_name") or "").startswith(_HIDDEN_APPS):
                continue
            if any(_HIDDEN_SQL in str(r.get(k) or "") for k in _TEXT_KEYS):
                continue
            pid = r.get("pid")
            if pid is not None and "backend_start" in r:
                self.seen[pid] = {**self.seen.get(pid, {}), **r}
            row = {k: v for k, v in r.items() if k not in _DROP_KEYS}
            for k in _TEXT_KEYS:
                if row.get(k):
                    row[k] = mask(row[k])[:MAX_TEXT]
            out.append(row)
        return out if len(out) <= MAX_ROWS else {"total_baris": len(out), "baris_pertama": out[:MAX_ROWS]}

    def _section(self, name: str):
        return self._clean(self._rows(SECTIONS[name], {"n": self.cfg.top_n}))

    # ------------------------------------------------------------------ alat
    def _t_ringkasan_database(self):
        return self._section("database")

    def _t_sesi_aktif(self):
        keys = ("connections_by_state", "active_sessions", "idle_in_tx", "oldest_transactions")
        return {k: self._section(k) for k in keys}

    def _t_pohon_lock(self):
        return {k: self._section(k) for k in ("root_blockers", "lock_waits", "locks_waiting")}

    def _t_query_teratas(self, urut: str):
        rows = self._rows(
            f"""
            SELECT queryid::text, userid::regrole::text AS username, calls,
                   round(total_exec_time::numeric, 1) AS total_ms, round(mean_exec_time::numeric, 1) AS mean_ms,
                   rows, shared_blks_read, temp_blks_written, left(query, 1500) AS query
            FROM pg_stat_statements
            WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
              AND userid NOT IN (SELECT oid FROM pg_roles WHERE rolname IN ('agent', 'agent_reader', 'monitor'))
              AND query NOT ILIKE '%%chaos\\_%%'
            ORDER BY {_QUERY_ORDER[urut]} DESC LIMIT %(n)s
            """,
            {"n": self.cfg.top_n},
        )
        return self._clean(rows)

    def _t_explain_query(self, queryid: str):
        row = self._db().execute(
            "SELECT query FROM pg_stat_statements WHERE queryid = %s::bigint "
            "AND dbid = (SELECT oid FROM pg_database WHERE datname = current_database()) LIMIT 1",
            (queryid,),
        ).fetchone()
        body = ((row or {}).get("query") or "").strip().rstrip(";")
        if not _SELECT_RE.match(body) or ";" in body or _HIDDEN_SQL in body:
            raise ValueError("hanya satu pernyataan SELECT/WITH yang bisa di-EXPLAIN")
        with self._db().transaction():
            self._db().execute("SET LOCAL statement_timeout = '3s'")
            lines = [list(x.values())[0] for x in self._db().execute("EXPLAIN (GENERIC_PLAN) " + body).fetchall()]
        return {"queryid": queryid, "rencana": mask("\n".join(lines))[:3000]}

    def _t_statistik_tabel(self):
        rows = self._section("table_stats")
        return [r for r in rows if _HIDDEN_SQL not in str(r.get("table_name"))] if isinstance(rows, list) else rows

    def _t_daftar_index(self, tabel: str):
        if _HIDDEN_SQL in tabel:
            raise ValueError("tabel tidak tersedia")
        return {
            "index": [r["indexdef"] for r in self._rows(
                "SELECT indexdef FROM pg_indexes WHERE schemaname = 'public' AND tablename = %s", (tabel,))],
            "materialized_view_terkait": self._rows(
                "SELECT matviewname, ispopulated, hasindexes FROM pg_matviews "
                "WHERE schemaname = 'public' AND strpos(lower(definition), lower(%s)) > 0", (tabel,)),
        }

    def _t_pengaturan(self):
        return self._section("settings")


# ---------------------------------------------------------------------- usulan tindakan
def _proposal(kind: str, row: dict, reason: str, cfg: Settings) -> dict:
    ok, why = policy.check(row.get("application_name"), row.get("usename"), kind)
    state = row.get("state")
    # umur minimum tetap berlaku sebagai pagar: LLM tidak bisa menghentikan sesi yang baru saja mulai
    age_field, min_age = (("state_age_s", cfg.conn_idle_min_age_s) if state == "idle in transaction"
                          else ("xact_age_s", cfg.lock_root_min_age_s))
    if state not in ("active", "idle in transaction"):
        ok, why = False, f"sesi berstatus '{state}', tidak ada yang perlu dihentikan"
    return {
        "kind": kind, "pid": row["pid"], "application_name": row.get("application_name"), "usename": row.get("usename"),
        "backend_start": row.get("backend_start"), "xact_start": row.get("xact_start"), "expect_state": state,
        "age_field": age_field, "min_age_s": min_age, "age_s": row.get(age_field), "reason": reason,
        "allowed": ok, "policy": why,
    }


def build_proposals(requests: list[dict], seen: dict[int, dict], cfg: Settings = settings) -> list[dict]:
    """Ubah permintaan LLM menjadi usulan untuk actions.execute. Hanya sesi yang benar-benar dilihat lewat alat.

    pid terisi  -> satu sesi itu (nama aplikasi harus cocok);
    pid kosong  -> semua sesi 'idle in transaction' milik application_name tersebut.
    """
    out, done = [], set()
    for req in requests:
        pid, app = req.get("pid"), req.get("application_name")
        if pid is not None:
            rows = [seen[pid]] if pid in seen and seen[pid].get("application_name") == app else []
        else:
            rows = [r for r in seen.values() if r.get("application_name") == app and r.get("state") == "idle in transaction"]
        for row in rows:
            if (req["kind"], row["pid"]) not in done:
                done.add((req["kind"], row["pid"]))
                out.append(_proposal(req["kind"], row, req.get("reason", ""), cfg))
    return out
