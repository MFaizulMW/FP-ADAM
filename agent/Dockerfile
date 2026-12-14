FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY siakad_agent ./siakad_agent
ENV PYTHONUNBUFFERED=1
EXPOSE 8080
CMD ["uvicorn", "siakad_agent.main:app", "--host", "0.0.0.0", "--port", "8080"]
