# Use Python 3.12 slim image as base
FROM python:3.12-slim

# Set working directory
WORKDIR /app

# Set environment variables.
# PIP_DEFAULT_TIMEOUT / PIP_RETRIES: builds on a home/residential link stall on
# pip's default 15s read timeout. Be patient and retry instead of failing the
# whole image build.
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=10

# Install system dependencies required for some Python packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    g++ \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better layer caching
COPY requirements.txt .

# Install Python dependencies
# No --trusted-host: it turned off TLS verification for PyPI, so anyone on the
# build machine's network path could serve the packages.
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY src/ ./src/
COPY docs_to_import/ ./docs_to_import/

# Create necessary directories for storage
RUN mkdir -p storage/vectorstore \
    storage/synth \
    storage/accuracy \
    storage/gold \
    storage/metrics \
    uploads \
    auth-data \
    initial_vectorstore

# Pre-build the RAG document index so cold starts don't need to re-parse PDFs.
# The resulting documents.json is baked into the image at /app/initial_vectorstore/
# and is used by SimpleRAG when the persistent-disk copy doesn't exist yet.
RUN cd /app/src && \
    VECTOR_STORE_PATH=/app/initial_vectorstore python -c "\
import os, sys; \
sys.path.insert(0, '.'); \
from rag.simple_rag import SimpleRAG; \
from rag.config_simple import RAGConfig; \
config = RAGConfig.from_env(); \
rag = SimpleRAG(config); \
print('[Docker build] Pre-built index:', len(rag.documents), 'documents'); \
"

# Create and switch to non-root user
RUN useradd -m -u 1000 -s /bin/bash appuser \
    && chown -R appuser:appuser /app

USER appuser

# Expose port 5000
EXPOSE 5000

# Set working directory to src for proper imports
WORKDIR /app/src

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD python -c "import requests; requests.get('http://localhost:5000/', timeout=5)"

# Release stamp, reported by GET /api/version and filled in by the deploy. After
# everything expensive on purpose: it changes on every build, and whatever comes
# after it loses the layer cache.
ARG APP_VERSION=dev
ARG APP_COMMIT=unknown
ENV APP_VERSION=${APP_VERSION} \
    APP_COMMIT=${APP_COMMIT}
LABEL org.opencontainers.image.source="https://github.com/Icar0S/SmartDataTest" \
      org.opencontainers.image.version="${APP_VERSION}" \
      org.opencontainers.image.revision="${APP_COMMIT}"

# Run the application with gunicorn.
#
# --workers 1 --threads 8: ONE process, several threads.
#
# The rate limiter stores its counters in process memory (memory://), so each
# worker kept its own. With two workers a nominal "10 per minute" admitted 20
# requests, measured. A single process makes the configured limit the real one.
#
# Threads restore the concurrency that dropping to one worker would otherwise
# cost: requests here spend most of their time waiting on Ollama or on disk,
# and a single-threaded worker would serialise every request behind the
# slowest LLM call. Threads share the process, so the counters stay shared.
#
# If this is ever scaled back to multiple workers or replicas, move
# RATELIMIT_STORAGE_URI to a shared backend (redis://...) at the same time, or
# the limits silently multiply again.
#
# --preload: load the app in the master process before forking so heavy
#            initialisation (RAG document loading) only runs once.
# --timeout 300: large CSV uploads need more than the 120s default.
CMD ["gunicorn", "--bind", "0.0.0.0:5000", "--workers", "1", "--threads", "8", "--worker-class", "gthread", "--timeout", "300", "--preload", "--access-logfile", "-", "--error-logfile", "-", "api:app"]
