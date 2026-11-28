# syntax=docker/dockerfile:1
FROM python:3.12-slim AS base

RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

FROM base AS builder
WORKDIR /build
COPY docker/mealbook/requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt
COPY lib/mcp-common /build/mcp-common
RUN pip install --no-cache-dir --prefix=/install /build/mcp-common

FROM base AS runtime
COPY --from=builder /install /usr/local
WORKDIR /app
COPY docker/mealbook/app/ .
RUN mkdir -p /data /data/backups

EXPOSE 8088

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8088/health', timeout=4)"

CMD ["python", "-m", "uvicorn", "mealbook.server:app", \
     "--host", "0.0.0.0", "--port", "8088", \
     "--proxy-headers", "--forwarded-allow-ips=*"]
