FROM node:24-alpine AS web
WORKDIR /web
COPY frontend/package*.json ./
RUN npm ci
COPY frontend/src.jsx frontend/index.html frontend/style.css frontend/vite.config.js ./
RUN npm run build

FROM python:3.12.10-slim
WORKDIR /app
ENV PYTHONPATH=/app/src PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    TIKTOKEN_CACHE_DIR=/app/tokenizer LANGSMITH_TRACING=false LANGCHAIN_TRACING_V2=false
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && pip check && \
    python -c "import tiktoken; tiktoken.get_encoding('cl100k_base')"
COPY --from=web /web/dist/ frontend/dist/
COPY .env.example ./
COPY data/ data/
COPY src/ src/
USER 65532:65532
CMD ["python", "-m", "nexo_api.worker"]
