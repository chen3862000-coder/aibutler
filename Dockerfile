FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.10.2 /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:${PATH}" \
    HOME="/home/aibutler" \
    XDG_CACHE_HOME="/home/aibutler/.cache" \
    PRISMA_PY_CACHE_DIR="/home/aibutler/.cache/prisma-python"

RUN groupadd --system --gid 10001 aibutler \
    && useradd --system --uid 10001 --gid 10001 --home-dir /home/aibutler --create-home aibutler

WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev
RUN mkdir -p /home/aibutler/.cache /app/.cache \
    && chown -R 10001:10001 /home/aibutler /app/.cache

USER 10001:10001

EXPOSE 8080
CMD ["/app/.venv/bin/uvicorn", "kmaas.api:app", "--host", "0.0.0.0", "--port", "8080"]
