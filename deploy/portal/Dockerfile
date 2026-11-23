# VPS field relay (portal/). Build from the repository root:
#   docker build -f deploy/portal/Dockerfile -t rem-portal .
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    PORTAL_DATABASE_URL="sqlite:////data/portal.db"

WORKDIR /app

# Dependencies first (cached layer). The project itself isn't installed; the portal and
# rem_shared packages run straight from /app. The portal does not import the `rem` package.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY portal ./portal
COPY rem_shared ./rem_shared

RUN useradd --system --uid 10001 --home-dir /nonexistent --shell /usr/sbin/nologin portal \
    && mkdir /data && chown portal /data
USER portal
VOLUME /data
EXPOSE 8090

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
    CMD python -c "import urllib.request as u; u.urlopen('http://127.0.0.1:8090/api/health', timeout=4)"

# ONE worker only: bib dedupe uses an in-process lock and the long-polls use in-process notifiers.
# The app creates its tables at startup; `init-db` is idempotent.
CMD ["sh", "-c", "python -m portal.cli init-db && exec python -m portal.cli run --host 0.0.0.0 --port 8090"]
