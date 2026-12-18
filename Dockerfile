FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WN_HOST=0.0.0.0 \
    WN_PORT=8080 \
    WN_CACHE_DIR=/app/cache

RUN pip install --no-cache-dir uv

COPY pyproject.toml uv.lock README.md ./
COPY wndemo ./wndemo

RUN uv sync --frozen --no-dev --extra wn3

ENV PATH="/app/.venv/bin:${PATH}"

EXPOSE 8080

CMD ["wndemo", "--host", "0.0.0.0"]
