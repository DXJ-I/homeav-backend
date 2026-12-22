# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /app

FROM base AS test
COPY requirements.txt requirements-dev.txt ./
RUN pip install -r requirements-dev.txt
COPY app_main.py auth.py backend_downloads.py content_policy.py download_jobs.py profiles.py providers.py radio.py schemas.py stream_clock.py subtitle_sync.py ./
COPY static ./static
COPY backend_tests ./backend_tests
COPY test_ai_watch_history.py ./
CMD ["python", "-m", "pytest", "-q", "backend_tests", "test_ai_watch_history.py"]

FROM base AS runtime
COPY requirements.txt ./
RUN pip install -r requirements.txt \
 && useradd --system --uid 10001 --no-create-home homeav
COPY app_main.py auth.py backend_downloads.py content_policy.py download_jobs.py profiles.py providers.py radio.py schemas.py stream_clock.py subtitle_sync.py ./
COPY static ./static
RUN mkdir -p /data && chown homeav:homeav /data
USER homeav
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=3).status == 200 else 1)"
CMD ["uvicorn", "app_main:app", "--host", "0.0.0.0", "--port", "8000"]
