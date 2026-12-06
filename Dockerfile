# syntax=docker/dockerfile:1.7
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/app/.venv
ARG HUB_EXTRAS=""
WORKDIR /app
COPY pyproject.toml uv.lock README.md ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project ${HUB_EXTRAS:+--extra $HUB_EXTRAS}
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable ${HUB_EXTRAS:+--extra $HUB_EXTRAS}

COPY config/model_aliases.yaml /app/model_aliases.yaml
RUN TIKTOKEN_CACHE_DIR=/app/tokenizers /app/.venv/bin/python -c 'import yaml,tiktoken; aliases=yaml.safe_load(open("/app/model_aliases.yaml"))["aliases"]; [tiktoken.get_encoding(c.get("tokenizer","cl100k_base")) for c in aliases.values()]'

FROM python:3.12-slim
# Tesseract OCR for the doc.ocr tool (tool executor); English and Hindi language data. DejaVu: the report PDF font (has ₹).
RUN apt-get update \
    && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-eng tesseract-ocr-hin fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
RUN groupadd --gid 10001 hub && useradd --uid 10001 --gid hub --no-create-home --shell /usr/sbin/nologin hub
WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY --from=build /app/tokenizers /app/tokenizers
COPY config ./config
ENV TIKTOKEN_CACHE_DIR=/app/tokenizers
ENV PATH=/app/.venv/bin:$PATH PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
USER 10001:10001
EXPOSE 8080 9000
CMD ["agent-hub", "api"]
