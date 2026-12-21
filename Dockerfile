# ---------- stage 1: build the SPA ----------
# Pinned: Vite 7 needs Node >= 22.12, and the tag keeps the build reproducible.
FROM node:22.22-alpine AS web
WORKDIR /web
ENV CI=1
RUN corepack enable
COPY frontend/package.json frontend/pnpm-lock.yaml ./
COPY frontend/pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm build

# ---------- stage 2: build the native manifest wheel ----------
# The wheel is built in a separate stage; the runtime image receives only the
# installed extension, never cargo, rustc, maturin or a target directory.
FROM python:3.13-slim AS manifest-wheel
ENV CARGO_HOME=/usr/local/cargo \
    RUSTUP_HOME=/usr/local/rustup \
    PATH=/usr/local/cargo/bin:$PATH
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*
RUN curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs -o /tmp/rustup-init.sh \
 && sh /tmp/rustup-init.sh -y --profile minimal --default-toolchain 1.89.0 \
 && rm /tmp/rustup-init.sh
RUN pip install --no-cache-dir maturin==1.16.0
WORKDIR /src
COPY rust ./rust
RUN maturin build --manifest-path rust/tgcopy-manifest-py/Cargo.toml --release --locked --out /wheels

# ---------- stage 3: python runtime ----------
FROM python:3.13-slim AS runtime
# Traceability for a candidate built from an uncommitted tree: the base commit
# alone is not enough, so the caller also passes a digest of the working diff.
ARG GIT_SHA=unknown
ARG SOURCE_DIRTY=unknown
ARG BUILD_TIME=unknown
ARG VERSION=dev
LABEL org.opencontainers.image.title="tg-copy" \
      org.opencontainers.image.description="Telegram-backed media library" \
      org.opencontainers.image.revision="$GIT_SHA" \
      org.opencontainers.image.version="$VERSION" \
      org.opencontainers.image.created="$BUILD_TIME" \
      io.tgcopy.source-dirty="$SOURCE_DIRTY"
# Build-time mirror override: some networks cannot reach pypi.org directly.
ARG PIP_INDEX_URL=https://pypi.org/simple
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates tzdata \
 && rm -rf /var/lib/apt/lists/*

# Logs and any local-time formatting follow the operator's zone, not UTC.
ENV TZ=Asia/Shanghai

# requirements.lock is uv's export of uv.lock: every version pinned, so a rebuild
# months from now installs the same FastAPI/SQLAlchemy/Telethon that was tested.
COPY pyproject.toml README.md requirements.lock ./
COPY backend ./backend
COPY --from=manifest-wheel /wheels /tmp/wheels
RUN pip install --no-cache-dir --upgrade pip \
 && pip install --no-cache-dir --index-url "$PIP_INDEX_URL" -r requirements.lock \
 && pip install --no-cache-dir --no-deps /tmp/wheels/*.whl \
 && pip install --no-cache-dir --no-deps . \
 && rm -rf /tmp/wheels

COPY --from=web /web/dist ./frontend/dist

RUN useradd --create-home --uid 10001 tgcopy \
 && mkdir -p /data \
 && chown -R tgcopy:tgcopy /app /data

USER tgcopy
ENV DATA_DIR=/data \
    HOST=0.0.0.0 \
    PORT=8000

EXPOSE 8000
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"

# An open dashboard WebSocket would otherwise keep uvicorn waiting for background
# tasks until Docker's stop timeout kills the process (exit 137).
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", "--timeout-graceful-shutdown", "10"]
