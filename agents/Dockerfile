# canopy-agents: Agno AgentOS with agents mounted at /agents. Built from the repo root: docker build -f agents/Dockerfile .
FROM python:3.12-slim

# ffmpeg converts audio a client sends; pandoc and weasyprint (pango) render replies to EPUB and PDF.
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg pandoc ca-certificates \
       libpango-1.0-0 libpangoft2-1.0-0 libharfbuzz-subset0 fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /usr/local/bin/uv

WORKDIR /app
COPY agents/pyproject.toml agents/uv.lock ./
COPY agents/src ./src
RUN uv sync --frozen --no-dev
COPY agents/examples /app/examples

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    AGENTS_DIR=/agents \
    AGENTS_DATA=/data \
    AGENTS_PORT=8798

LABEL org.opencontainers.image.source="https://github.com/danielrosehill/Canopy" \
      org.opencontainers.image.licenses="MIT"

EXPOSE 8798
CMD ["canopy-agents", "serve"]
