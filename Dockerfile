FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1
ENV BM_DB_PATH=/data/bookmarks.db

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py .
COPY static ./static

# Non-root user, /data is the volume for SQLite
RUN useradd --system --no-create-home appuser \
    && mkdir /data \
    && chown appuser /data
USER appuser

EXPOSE 8122

# 1 worker is required: sync_lock / rate_lock / rate_state live in process memory
CMD ["gunicorn", "--bind", "0.0.0.0:8122", "--workers", "1", "--threads", "4", "app:app"]
