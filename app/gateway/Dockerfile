FROM python:3.13-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

WORKDIR /app

ENV PYTHONPATH=/app
COPY artifact_storage/ ./artifact_storage/
COPY gateway/ ./gateway/

WORKDIR /app/gateway

RUN uv sync --no-dev

EXPOSE 8000

CMD ["uv", "run", "--no-sync", "python", "src/main.py"]
