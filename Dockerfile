# Build the frontend once into /web/dist; FastAPI serves it from /app/web/dist.
FROM node:22.23.2-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 openssh-client \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONPATH=/app:/opengpu PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch torchvision \
    && pip install --no-cache-dir -r requirements.txt
COPY vendor/opengpu /opengpu/opengpu
COPY . .
COPY --from=web /web/dist /app/web/dist
