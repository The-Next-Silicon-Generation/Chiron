# Chiron backend-core image (FastAPI, CONV §2). Build context = repo root.
# Multi-stage: dependencies are installed into a venv in the builder, the runtime only gets
# the venv + app/. Runs as the non-root user chiron (uid 10001).

ARG PYTHON_IMAGE=python:3.13.18-slim-trixie

# ---------------------------------------------------------------- builder
FROM ${PYTHON_IMAGE} AS builder
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
COPY requirements.txt .
RUN pip install -r requirements.txt

# ---------------------------------------------------------------- runtime
FROM ${PYTHON_IMAGE} AS runtime
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    DB_PATH=/data/chiron.db

# /data holds the SQLite database (named volume chiron-data). It is created and owned by
# uid 10001 before USER so a fresh named volume inherits the ownership.
RUN groupadd --system --gid 10001 chiron \
    && useradd --system --uid 10001 --gid chiron --no-create-home chiron \
    && mkdir -p /data \
    && chown 10001:10001 /data

COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
COPY --chown=root:root app/ app/

USER 10001:10001
EXPOSE 8001

HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8001/health', timeout=2)"]

# One worker on purpose: per-astronaut state, the ML connection and dashboard clients live in
# this process. --ws-max-size 65536: frames above it are closed with 1009 (docs/api/websockets.md §1.2).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8001", "--workers", "1", "--ws-max-size", "65536"]
