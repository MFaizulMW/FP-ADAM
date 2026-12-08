"""Metrik Prometheus sisi aplikasi (diekspos di /metrics)."""
from prometheus_client import Counter, Gauge, Histogram

REQ_LATENCY = Histogram(
    "siakad_http_request_duration_seconds",
    "Latensi request API SIAKAD",
    ["method", "route", "status"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 15, 30),
)
IN_FLIGHT = Gauge("siakad_http_requests_in_flight", "Request yang sedang diproses")

SCENARIO_ENABLED = Gauge("siakad_scenario_enabled", "1 bila skenario ON", ["scenario"])
SCENARIO_FIXED = Gauge("siakad_scenario_fixed", "1 bila mode perbaikan skenario aktif", ["scenario"])
WORKER_OPS = Counter(
    "siakad_scenario_worker_ops_total",
    "Operasi beban latar yang dijalankan worker skenario",
    ["scenario", "result"],
)
DEADLOCKS_SEEN = Counter("siakad_deadlocks_seen_total", "Error deadlock (40P01) yang diterima aplikasi")

LEAKED_CONNECTIONS = Gauge("siakad_leaked_connections", "Koneksi 'bocor' (skenario connection_exhaustion)")
POOL_SIZE = Gauge("siakad_pool_size", "Jumlah koneksi di pool aplikasi")
POOL_AVAILABLE = Gauge("siakad_pool_available", "Koneksi idle di pool aplikasi")
POOL_WAITING = Gauge("siakad_pool_requests_waiting", "Request yang mengantre koneksi pool")
POOL_MAX = Gauge("siakad_pool_max", "Ukuran maksimum pool aplikasi")
