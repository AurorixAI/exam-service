# The base image is pinned by digest (READY-1 E6d): a new Debian/Chromium arrives with a deliberate change of this line, not by surprise on a build day.
# python:3.11-slim, digest read 10.12.2026; the Chromium version is written to the log at start and shown in /health.
FROM python:3.11-slim@sha256:9534e5a8e315485d4061ed659af0fd78a284c015f9b73661b41d6bab25604534

WORKDIR /app

RUN apt-get update && apt-get install -y \
    gcc \
    libpq-dev \
    curl \
    chromium \
    fonts-dejavu-core \
    fonts-liberation2 \
    libfreetype6 \
    libpng16-16 \
    nodejs \
    npm \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY package.json .
RUN npm install --omit=dev --ignore-scripts

COPY . .

ENV MPLCONFIGDIR=/tmp/matplotlib
# glibc arenas: two per process, not one per thread (the print path runs in a pool of threads) - READY-1 contract 7; the server compose sets the same
ENV MALLOC_ARENA_MAX=2

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -f http://localhost:8003/health || exit 1

# Non-root user
RUN addgroup --system appgroup && adduser --system --ingroup appgroup appuser
RUN chown -R appuser:appgroup /app
USER appuser

EXPOSE 8003

CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "8003", "--workers", "2"]
