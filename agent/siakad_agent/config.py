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


settings = Settings()
