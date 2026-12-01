FROM python:3.12-slim

RUN useradd --create-home --uid 10001 pangea
WORKDIR /app

COPY pyproject.toml README.md LICENSE ./
COPY src ./src

RUN pip install --no-cache-dir . && rm -rf /root/.cache

USER 10001
ENTRYPOINT ["pangea-mcp"]
