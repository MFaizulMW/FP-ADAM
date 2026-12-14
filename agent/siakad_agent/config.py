import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Settings:
    # role `agent` dibuat oleh db/init/03_agent_role.sh
    db_dsn: str = field(default_factory=lambda: os.environ.get("AGENT_DB_DSN", "postgresql://agent:agent@localhost:5432/siakad"))
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("AGENT_DATA_DIR", "./data")))
    # koneksi cepat gagal: saat DB penuh/mati agen tidak boleh ikut menggantung
    connect_timeout_s: int = field(default_factory=lambda: int(os.environ.get("AGENT_CONNECT_TIMEOUT_S", "3")))
    statement_timeout_ms: int = field(default_factory=lambda: int(os.environ.get("AGENT_STATEMENT_TIMEOUT_MS", "5000")))
    top_n: int = field(default_factory=lambda: int(os.environ.get("AGENT_TOP_N", "10")))

    # ---- tindakan otomatis ----
    # AMAN BAWAAN: hanya nilai eksplisit false/0/no/off yang mematikan dry-run.
    dry_run: bool = field(default_factory=lambda: os.environ.get("AGENT_DRY_RUN", "true").strip().lower() not in ("false", "0", "no", "off"))
    # pemegang lock baru dianggap "macet" bila transaksinya sudah selama ini (dtk); lebih singkat = kontensi biasa
    lock_root_min_age_s: float = field(default_factory=lambda: float(os.environ.get("AGENT_LOCK_ROOT_MIN_AGE_S", "30")))
    # sesi idle in transaction dianggap bocor bila diam selama ini (dtk)
    conn_idle_min_age_s: float = field(default_factory=lambda: float(os.environ.get("AGENT_CONN_IDLE_MIN_AGE_S", "20")))
    # transaksi dianggap terlalu panjang (selaras dengan alert LongTransaction: 60 dtk)
    tx_max_age_s: float = field(default_factory=lambda: float(os.environ.get("AGENT_TX_MAX_AGE_S", "60")))
    # batas jumlah tindakan per insiden (pengaman bila terjadi salah deteksi massal)
    max_actions: int = field(default_factory=lambda: int(os.environ.get("AGENT_MAX_ACTIONS", "100")))

    # ---- resume report (tahap 4) ----
    # bot & grup Telegram yang sama dengan contact point Grafana
    telegram_bot_token: str = field(default_factory=lambda: os.environ.get("TELEGRAM_BOT_TOKEN", ""))
    telegram_chat_id: str = field(default_factory=lambda: os.environ.get("TELEGRAM_CHAT_ID", ""))
    report_telegram: bool = field(default_factory=lambda: os.environ.get("AGENT_REPORT_TELEGRAM", "true").strip().lower() not in ("false", "0", "no", "off"))
    telegram_timeout_s: float = field(default_factory=lambda: float(os.environ.get("AGENT_TELEGRAM_TIMEOUT_S", "10")))
    # alamat agen yang dicantumkan di laporan (untuk membuka detail insiden)
    public_url: str = field(default_factory=lambda: os.environ.get("AGENT_PUBLIC_URL", "http://localhost:8080"))


settings = Settings()
