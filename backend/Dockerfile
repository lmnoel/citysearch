# syntax=docker/dockerfile:1

FROM python:3.13-slim AS runtime
WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libexpat1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /usr/local/bin/uv

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

COPY backend/pyproject.toml backend/uv.lock backend/.python-version ./backend/
COPY backend/src ./backend/src
RUN uv --directory backend sync --frozen --no-dev

RUN useradd --create-home --shell /bin/sh citysearch \
    && mkdir -p /app/data/cache \
    && chown -R citysearch:citysearch /app/data

USER citysearch

RUN /app/backend/.venv/bin/python -c "import osmium; from citysearch.api import create_app; assert create_app() is not None; print('Smoke test OK')"

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" || exit 1

CMD ["/app/backend/.venv/bin/citysearch", "serve", "--host", "0.0.0.0", "--port", "8000", "--cache-dir", "/app/data/cache"]
