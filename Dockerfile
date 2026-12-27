FROM python:3.12-slim
WORKDIR /app
COPY requirements*.txt ./
ARG LIVE=0
RUN if [ "$LIVE" = 1 ]; then pip install --no-cache-dir -r requirements-live.txt; else pip install --no-cache-dir -r requirements.txt; fi
COPY *.py index.html ./
ENV PYTHONUNBUFFERED=1 FASTEMBED_CACHE_PATH=/data/embeddings
