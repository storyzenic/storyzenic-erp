# syntax=docker/dockerfile:1
# Base images are pinned by digest; Dependabot (docker ecosystem) proposes refreshes. Rebuild with `--pull`.
# Default target is `runtime`. `--target test` is the CI/dev image (toolchain, suite, and the files the suite reads). CI runs `pytest -q` in it.
ARG PYTHON_IMAGE=python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

FROM ${PYTHON_IMAGE} AS builder
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1
WORKDIR /build
COPY requirements.lock requirements-dev.lock ./
RUN python -m venv /opt/venv \
    && /opt/venv/bin/pip install --require-hashes -r requirements.lock

FROM builder AS test-deps
RUN /opt/venv/bin/pip install --require-hashes -r requirements-dev.lock

FROM ${PYTHON_IMAGE} AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH
WORKDIR /app
# dnsutils provides nslookup for the adapter DNS checks; no curl or libpq (psycopg[binary] is self-contained).
RUN apt-get update && apt-get upgrade -y --no-install-recommends && apt-get install -y --no-install-recommends dnsutils \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system appuser \
    && useradd --system --gid appuser --home-dir /nonexistent --no-create-home --shell /usr/sbin/nologin appuser

FROM base AS test
RUN apt-get update && apt-get install -y --no-install-recommends postgresql-client bash git libatomic1 \
    && rm -rf /var/lib/apt/lists/*
COPY --from=test-deps /opt/venv /opt/venv
# Chromium for tests/e2e, at the version the locked Playwright expects (its Node driver needs libatomic1). Not part of the runtime image.
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/ms-playwright
RUN python -m playwright install --with-deps --only-shell chromium
COPY . .
# The suite writes agent queue files under the checkout. This stage is not the production image.
RUN chmod -R a+rwX /app
# hadolint ignore=DL3066
USER appuser
CMD ["pytest", "-q"]

FROM base AS runtime
COPY --from=builder /opt/venv /opt/venv
# Code stays root-owned and read-only for the runtime user.
COPY . .
RUN rm -rf /app/tests /app/seed.py /app/docs /app/.github /app/caddy \
    && find /app -maxdepth 1 \( -name '*.md' -o -name 'Dockerfile*' -o -name 'docker-compose*.yml' -o -name 'Caddyfile' -o -name 'requirements-dev.txt' -o -name '.dockerignore' -o -name '.gitignore' \) -delete
# hadolint ignore=DL3066
USER appuser
EXPOSE 5000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/healthz', timeout=4)"]
CMD ["gunicorn", "-c", "gunicorn.conf.py", "wsgi:app"]
