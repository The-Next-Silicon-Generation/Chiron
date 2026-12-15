# syntax=docker/dockerfile:1
# ML service image: GRU forecaster + delta + zones behind a WebSocket.
# Build context = ml/   ->   docker build -t spaceapps-ml:dev ml/

ARG PYTHON_VERSION=3.12

# ---------------------------------------------------------------- builder
FROM python:${PYTHON_VERSION}-slim AS builder
ARG TORCH_VERSION=2.15.0
ARG TORCH_INDEX_URL=https://download.pytorch.org/whl/cpu
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"
# CPU-only torch: no CUDA libraries (keeps the image ~1 GB instead of several GB)
RUN pip install "torch==${TORCH_VERSION}" --index-url "${TORCH_INDEX_URL}"
COPY requirements.txt .
RUN pip install -r requirements.txt

# ---------------------------------------------------------------- runtime
FROM python:${PYTHON_VERSION}-slim AS runtime
ARG MODEL_VERSION=gru_v1
ARG GIT_SHA=unknown
LABEL org.opencontainers.image.title="spaceapps-ml" \
      org.opencontainers.image.description="Vital-sign forecaster + delta + alert zones (WebSocket)" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      ai.spaceapps.model-version="${MODEL_VERSION}"

ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=2 \
    ML_MODEL_PATH=/app/models/${MODEL_VERSION}.pt \
    ML_ZONES_PATH=/app/models/zone_thresholds.json \
    ML_MODEL_VERSION=${MODEL_VERSION} \
    ML_PORT=8100

RUN groupadd --system --gid 10001 ml && useradd --system --uid 10001 --gid ml --no-create-home ml
COPY --from=builder /opt/venv /opt/venv
WORKDIR /app
COPY --chown=root:root vitals_forecaster/ vitals_forecaster/
COPY --chown=root:root service/ service/
COPY --chown=root:root models/${MODEL_VERSION}.pt models/zone_thresholds.json models/

USER ml
EXPOSE 8100
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import os,urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ['ML_PORT']}/health\", timeout=2)"]

# One worker on purpose: each astronaut's window lives in this process's memory.
CMD ["sh", "-c", "exec uvicorn service.app:app --host 0.0.0.0 --port ${ML_PORT} --workers 1 --no-server-header"]
