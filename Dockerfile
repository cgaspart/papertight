# Build the frontend once into /web/dist; FastAPI serves it from /app/web/dist.
FROM node:26.14.0-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.12-slim
LABEL org.opencontainers.image.title="papertight" \
      org.opencontainers.image.description="Open-source AI document workspace for invoices, contracts, bank statements and scans. Hosted version at https://papertight.app" \
      org.opencontainers.image.url="https://papertight.app" \
      org.opencontainers.image.source="https://github.com/cgaspart/papertight" \
      org.opencontainers.image.documentation="https://github.com/cgaspart/papertight#readme" \
      org.opencontainers.image.licenses="AGPL-3.0-only"
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgl1 libglib2.0-0 openssh-client \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONPATH=/app:/opengpu PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt requirements-dev.txt ./
# INSTALL_DEV=1 (set by docker-compose.dev.yml) adds pytest and the dev tools' extras.
ARG INSTALL_DEV=0
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu torch torchvision \
    && pip install --no-cache-dir -r requirements.txt \
    && if [ "$INSTALL_DEV" = "1" ]; then pip install --no-cache-dir -r requirements-dev.txt; fi
COPY vendor/opengpu /opengpu/opengpu
COPY classeur ./classeur
COPY tests ./tests
COPY --from=web /web/dist /app/web/dist
