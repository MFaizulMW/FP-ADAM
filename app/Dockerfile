FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY siakad ./siakad

EXPOSE 8000
# Satu proses async: state skenario disimpan di memori + tabel chaos_scenario.
CMD ["uvicorn", "siakad.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--timeout-keep-alive", "30"]
