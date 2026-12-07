FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install --no-cache-dir . \
    && useradd --system --uid 10001 --create-home mcp

USER mcp
EXPOSE 8001

ENTRYPOINT ["piapav-mcp"]
CMD ["--transport", "streamable-http", "--host", "0.0.0.0", "--port", "8001"]
