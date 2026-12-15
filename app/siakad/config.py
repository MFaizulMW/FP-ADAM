import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str = os.getenv("DATABASE_URL", "postgresql://siakad:siakad@localhost:5432/siakad")
    pool_min: int = int(os.getenv("POOL_MIN", "5"))
    pool_max: int = int(os.getenv("POOL_MAX", "20"))
    # berapa lama request menunggu koneksi dari pool sebelum 503
    pool_timeout_s: float = float(os.getenv("POOL_TIMEOUT_S", "10"))
    # query aplikasi yang lebih lama dari ini dibatalkan (-> HTTP 504)
    statement_timeout_ms: int = int(os.getenv("STATEMENT_TIMEOUT_MS", "15000"))
    secret_key: str = os.getenv("SECRET_KEY", "dev-secret-change-me")
    admin_token: str = os.getenv("ADMIN_TOKEN", "siakad-admin")
    token_ttl_s: int = int(os.getenv("TOKEN_TTL_S", "86400"))
    # password semua akun hasil seed (db/seed/seed.sql)
    seed_password: str = os.getenv("SEED_PASSWORD", "password123")
    # halaman /uji membaca status alert Grafana & insiden agen lewat aplikasi (network compose)
    grafana_url: str = os.getenv("GRAFANA_URL", "http://grafana:3000")
    grafana_user: str = os.getenv("GRAFANA_USER", "admin")
    grafana_password: str = os.getenv("GRAFANA_PASSWORD", "admin")
    agent_url: str = os.getenv("AGENT_URL", "http://agent:8080")


settings = Settings()
