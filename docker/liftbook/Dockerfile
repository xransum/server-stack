# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

# ---------------------------------------------------------------------------
# Build stage
# ---------------------------------------------------------------------------
FROM base AS builder

WORKDIR /build
COPY docker/liftbook/requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

COPY lib/mcp-common /build/mcp-common
RUN pip install --no-cache-dir --prefix=/install /build/mcp-common

# ---------------------------------------------------------------------------
# Runtime stage
# ---------------------------------------------------------------------------
FROM base AS runtime

COPY --from=builder /install /usr/local

WORKDIR /app
COPY docker/liftbook/app/ .

RUN mkdir -p /data /data/backups

EXPOSE 8087

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8087/health', timeout=4)"

CMD ["python", "-m", "uvicorn", "liftbook.server:app", \
     "--host", "0.0.0.0", "--port", "8087", \
     "--proxy-headers", "--forwarded-allow-ips=*"]
