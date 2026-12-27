FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8765

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    ca-certificates \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml ./
COPY paradox ./paradox

RUN pip install --upgrade pip && pip install .

RUN mkdir -p /root/.paradox

EXPOSE 8765

CMD ["sh", "-c", "uvicorn paradox.server.app:app --host 0.0.0.0 --port ${PORT:-8765}"]
