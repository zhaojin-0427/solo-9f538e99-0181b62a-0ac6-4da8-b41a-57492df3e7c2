FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    RADIO_DB_PATH=/data/radio.db \
    RADIO_SEED=1 \
    RADIO_STARTUP_CHECK=sync

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY radio ./radio

RUN mkdir -p /data
VOLUME ["/data"]

EXPOSE 8000

# /health is still HTTP 200 when degraded (so operators can inspect it), so
# the container healthcheck inspects the JSON body and fails on a failed
# timezone self-check or a collision, keeping the orchestration status honest.
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
    CMD python -c "import json,sys,urllib.request; \
body=json.load(urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=2)); \
sys.exit(0 if body.get('status')=='ok' else 1)" || exit 1

CMD ["uvicorn", "radio.main:app", "--host", "0.0.0.0", "--port", "8000"]
