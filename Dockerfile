FROM python:3.12-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /build
COPY requirements.txt ./

# Exclude test-only pytest and install into a clean prefix for the runtime stage.
RUN grep -vE '^\s*pytest([<>=!~ ]|$)' requirements.txt > requirements.prod.txt \
    && pip install --no-cache-dir --prefix=/install -r requirements.prod.txt


FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORT=8765 \
    PARADOX_DATA_DIR=/home/paradox/.paradox \
    PATH="/home/paradox/.local/bin:${PATH}"

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    curl \
    git \
    tesseract-ocr \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 1000 paradox \
    && useradd --uid 1000 --gid paradox --create-home --home-dir /home/paradox --shell /usr/sbin/nologin paradox

COPY --from=builder /install /usr/local

WORKDIR /app
COPY --chown=paradox:paradox pyproject.toml ./
COPY --chown=paradox:paradox paradox ./paradox
COPY --chown=paradox:paradox evals ./evals

RUN mkdir -p /home/paradox/.paradox /home/paradox/Documents /home/paradox/Downloads /home/paradox/.local/bin /home/paradox/.local/share/applications \
    && chown -R paradox:paradox /home/paradox/.paradox /home/paradox/Documents /home/paradox/Downloads /home/paradox/.local

USER paradox

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT:-8765}/api/health" || exit 1

CMD ["sh", "-c", "uvicorn paradox.server.app:app --host 0.0.0.0 --port ${PORT:-8765}"]
