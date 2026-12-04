# Multi-stage Dockerfile for Hugging Face Spaces, Render & Docker Compose deployment
FROM node:20-alpine AS frontend-builder

WORKDIR /frontend
COPY frontend/package*.json ./
RUN npm ci --silent
COPY frontend/ ./
RUN npm run build


FROM python:3.12-slim

# Create non-root user (required by Hugging Face Spaces Docker runtime)
RUN useradd -m -u 1000 user

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/home/user \
    PATH="/home/user/.local/bin:$PATH" \
    PORT=8000

RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/
COPY scripts/ ./scripts/
COPY app.py daemon.py .env.example ./
COPY --from=frontend-builder /frontend/dist ./frontend/dist

RUN mkdir -p /app/.cache/ml /app/.models /home/user/.cache \
    && chown -R user:user /app /home/user

USER user

EXPOSE 8000

CMD ["sh", "-c", "uvicorn src.api_server:app --host 0.0.0.0 --port ${PORT:-8000}"]
