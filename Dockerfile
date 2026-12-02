FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

WORKDIR /app

# Install uv from official static binary image
COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /uvx /usr/local/bin/

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY app ./app

RUN useradd --create-home --uid 10001 relayuser \
    && chown -R relayuser:relayuser /app
USER relayuser

# Default stays loopback-safe; override HOST=0.0.0.0 only on a trusted container network
# together with DOWNSTREAM_API_KEY.
ENV HOST=127.0.0.1 \
    PORT=8000 \
    UPSTREAM_MODE=mock \
    AUTH_PROVIDER=mock

EXPOSE 8000

CMD [".venv/bin/python", "-m", "app"]
