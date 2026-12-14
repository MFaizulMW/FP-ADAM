"""Kebijakan tindakan: sesi mana yang boleh dihentikan agen, dan dengan cara apa.

Sumber: tabel application_name dari tim Simulasi (agent/README.md). Urutan aturan penting:
cocok pertama yang dipakai. Aplikasi yang tidak dikenal TIDAK PERNAH dihentikan otomatis.

  cancel    = pg_cancel_backend    (membatalkan query yang sedang berjalan, sesi tetap hidup)
  terminate = pg_terminate_backend (memutus sesi; satu-satunya cara untuk sesi 'idle in transaction')
"""
from fnmatch import fnmatchcase

# jangan disentuh, apa pun alasannya
PROTECTED_APPS = ("siakad-chaos-admin", "siakad-panel-status", "siakad-agent", "postgres_exporter")
PROTECTED_USERS = ("postgres", "monitor", "agent")

# (pola application_name, tindakan yang diizinkan, catatan)
RULES = (
    ("siakad-api-leaky", ("cancel", "terminate"), "koneksi bocor (skenario 3)"),
    ("siakad-job-rekonsiliasi-*", ("cancel", "terminate"), "job rekonsiliasi pembayaran (skenario 5)"),
    ("siakad-api", ("cancel",), "pool aplikasi normal: hanya boleh membatalkan query, tidak memutus sesi"),
    ("siakad-job-update-nilai", (), "job UPDATE massal (skenario 7): ditangani lewat VACUUM, bukan dihentikan"),
    ("siakad-tukar-kelas-*", (), "worker tukar kelas (skenario 6): deadlock sudah diselesaikan PostgreSQL"),
)


def check(application_name: str | None, usename: str | None, kind: str) -> tuple[bool, str]:
    """Apakah tindakan `kind` boleh dilakukan pada sesi ini? Mengembalikan (boleh, alasan)."""
    app = application_name or ""
    if usename in PROTECTED_USERS:
        return False, f"role {usename} dilindungi"
    if app in PROTECTED_APPS:
        return False, f"aplikasi {app} dilindungi (kontrol/pemantauan)"
    for pattern, allowed, note in RULES:
        if fnmatchcase(app, pattern):
            if kind in allowed:
                return True, f"{note}: {kind} diizinkan"
            if not allowed:
                return False, f"{note}: tidak dihentikan"
            return False, f"{note}: hanya {'/'.join(allowed)} yang diizinkan, bukan {kind}"
    return False, f"aplikasi '{app or '(tanpa nama)'}' tidak dikenal: tidak dihentikan otomatis"
