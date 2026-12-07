# syntax=docker/dockerfile:1.7
#
# Kyma-specific build for the SAP LiteLLM proxy.
#
# This is the dedicated Dockerfile for the Kyma deployment (ghcr.io/
# guilherme-segantini/litellm-sap:latest-kyma). It is intentionally separate
# from litellm/deploy/docker/Dockerfile so Kyma-only build choices live in one
# place and never affect other consumers.
#
# Build (from the repo root, not this folder):
#   docker buildx build --platform linux/amd64 \
#     --file deploy/kubernetes/kyma/Dockerfile \
#     --tag ghcr.io/guilherme-segantini/litellm-sap:latest-kyma \
#     --load .
#
# Relationship to upstream litellm/deploy/docker/Dockerfile:
#   This tracks upstream's *standard* flavor and the new repo layout (wheel-based
#   install, the litellm/runtime gateway module, the maturin-built Rust bridge),
#   but drops everything the Kyma deployment does not use:
#     - No fips stages (Kyma runs the standard flavor).
#     - No pgbouncer. The Kyma deployment connects to Postgres directly via
#       DATABASE_URL and overrides the container command to run `litellm`
#       directly, so the pgbouncer binary is never invoked.
#     - No nginx / liteadmin. Kyma exposes only port 4000 and serves the admin
#       UI from the proxy itself; it does not use the nginx (3000) or admin-agent
#       (4001) surfaces.
#   The Kyma deployment sets `command: [litellm]`, so the image ENTRYPOINT is not
#   load-bearing; `litellm` (litellm_cli.main:proxy_server) resolves from the venv.

# Base images
ARG LITELLM_BUILD_IMAGE=cgr.dev/chainguard/wolfi-base@sha256:2e22ccbdda930c47e6b315a6a41a7480c595fc0a0ddfadda0fad58b1edb86e54
ARG LITELLM_RUNTIME_IMAGE=cgr.dev/chainguard/wolfi-base@sha256:2e22ccbdda930c47e6b315a6a41a7480c595fc0a0ddfadda0fad58b1edb86e54
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.11.7@sha256:240fb85ab0f263ef12f492d8476aa3a2e4e1e333f7d67fbdd923d00a506a516a
# Pinned by digest like the other base images; bump explicitly on Node upgrades.
ARG UI_BUILD_IMAGE=node:24.19-alpine3.24@sha256:d32cdf619f63fe0471182d08996dd516c6275bb5fd31ae06e55a570bd9e1ad43

FROM $UV_IMAGE AS uvbin

# Prisma needs an OpenSSL 3.x shared lib at runtime; build it once here so the
# runtime image does not have to carry build tooling. Mirrors upstream's
# prisma-openssl-builder stage.
FROM $LITELLM_BUILD_IMAGE AS prisma-openssl-builder
ARG OPENSSL_VERSION=3.5.9
ARG OPENSSL_SHA256=603f5602e2eef00d77fbd429d34dcd5822bb301757a1bc9cdb24c670f1eb859a
USER root
RUN apk add --no-cache build-base perl curl
WORKDIR /build
RUN curl -fsSL -o openssl.tar.gz "https://github.com/openssl/openssl/releases/download/openssl-${OPENSSL_VERSION}/openssl-${OPENSSL_VERSION}.tar.gz" && \
    echo "${OPENSSL_SHA256}  openssl.tar.gz" | sha256sum -c - && \
    tar xzf openssl.tar.gz --strip-components=1 && \
    ./Configure --prefix=/opt/prisma-openssl --openssldir=/opt/prisma-openssl/ssl shared no-tests && \
    make -s -j"$(nproc)" build_libs && \
    mkdir -p /runtime/usr/lib /runtime/opt/prisma-openssl/ssl && \
    install -m 0755 libssl.so.3 libcrypto.so.3 /runtime/usr/lib/ && \
    ln -s /etc/ssl/cert.pem /etc/ssl/certs /runtime/opt/prisma-openssl/ssl/

# Admin UI builder. Pinned to the build platform so the architecture-independent
# Next.js static export compiles once natively even in a multi-arch build,
# instead of once per target arch under QEMU.
FROM --platform=$BUILDPLATFORM $UI_BUILD_IMAGE AS ui-builder

ENV NEXT_TELEMETRY_DISABLED=1 \
    npm_config_fund=false \
    npm_config_audit=false

WORKDIR /ui

COPY litellm/ui/litellm-dashboard/package.json litellm/ui/litellm-dashboard/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci --prefer-offline

COPY litellm/ui/litellm-dashboard/ ./
RUN npm run build

# Builder stage
FROM $LITELLM_BUILD_IMAGE AS builder
WORKDIR /app
USER root

COPY --from=uvbin /uv /usr/local/bin/uv
COPY --from=uvbin /uvx /usr/local/bin/uvx

RUN for i in 1 2 3; do \
      apk add --no-cache \
        bash \
        gcc \
        python-3.13 \
        python-3.13-dev \
        rust \
        openssl \
        libssl3 \
        openssl-dev \
        nodejs \
        npm \
        libsndfile && break || sleep 5; \
    done

ENV UV_PROJECT_ENVIRONMENT=/app/.venv \
    CARGO_NET_RETRY=5 \
    CARGO_HTTP_MULTIPLEXING=false \
    SQLX_OFFLINE=true \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    PATH="/app/.venv/bin:${PATH}" \
    LITELLM_NON_ROOT=true \
    XDG_CACHE_HOME=/app/.cache

# Copy dependency metadata first for layer caching (new upstream layout: the
# workspace members live under litellm/).
COPY pyproject.toml uv.lock ./
COPY litellm/enterprise/pyproject.toml litellm/enterprise/
COPY litellm/proxy-extras/pyproject.toml litellm/proxy-extras/
COPY litellm/packaging/litellm-proxy/pyproject.toml litellm/packaging/litellm-proxy/

# Install third-party dependencies (cached unless pyproject.toml/uv.lock change)
RUN --mount=type=cache,target=/app/.cache/uv,id=litellm-uv-cache \
    uv sync --frozen --no-install-project --no-install-workspace --no-default-groups --no-editable \
    --extra proxy \
    --extra proxy-runtime \
    --extra extra_proxy \
    --extra semantic-router \
    --extra saml \
    --extra bedrock-realtime \
    --python python3.13

# Copy full source tree
COPY . .

# Replace the committed UI bundle with the one built from this exact source.
# Clearing first drops the committed bundle's content-hashed chunks that COPY
# would otherwise leave behind alongside the fresh ones.
RUN rm -rf litellm/proxy/_experimental/out
COPY --from=ui-builder /ui/out/. litellm/proxy/_experimental/out/

# Applies the enterprise color override when present; a no-op for the standard
# build (the script exits 0 when no enterprise_colors.json exists).
RUN sed -i 's/\r$//' litellm/deploy/docker/build_admin_ui.sh && \
    chmod +x litellm/deploy/docker/build_admin_ui.sh && \
    ./litellm/deploy/docker/build_admin_ui.sh

# Build and install the project as a wheel (upstream's current install model),
# then install remaining workspace deps into the venv.
RUN --mount=type=cache,target=/app/.cache/uv,id=litellm-uv-cache \
    uv build --package litellm-proxy --wheel --out-dir /wheels
RUN --mount=type=cache,target=/app/.cache/uv,id=litellm-uv-cache \
    uv sync --frozen --no-install-package litellm-proxy --no-default-groups --no-editable \
    --extra proxy \
    --extra proxy-runtime \
    --extra extra_proxy \
    --extra semantic-router \
    --extra saml \
    --extra bedrock-realtime \
    --python python3.13
RUN uv pip install --python /app/.venv/bin/python --no-deps /wheels/litellm_proxy-*.whl

# enterprise/ and runtime/ are imported by source path at runtime; place them
# next to the installed litellm package in site-packages (mirrors upstream).
RUN cp -r litellm/enterprise litellm/runtime "$(.venv/bin/python -c 'import sysconfig; print(sysconfig.get_path("purelib"))')/litellm/"

RUN HOME=/opt/prisma XDG_CACHE_HOME=/opt/prisma/.cache PRISMA_BINARY_CACHE_DIR=/opt/prisma/binaries \
    npm_config_cache=/root/.npm \
    prisma generate --schema=litellm/schema.prisma

RUN mkdir -p /var/lib/litellm/ui /var/lib/litellm/assets && \
    cp -r litellm/proxy/_experimental/out/. /var/lib/litellm/ui/ && \
    cp litellm/proxy/logo.png /var/lib/litellm/assets/logo.png && \
    touch /var/lib/litellm/ui/.litellm_ui_ready

FROM $LITELLM_RUNTIME_IMAGE AS runtime
WORKDIR /app
USER root

# The base image only configures Chainguard's authenticated apk repo; add the
# public Wolfi repo so `apk add` also works for anyone installing extra packages
# into a running container. https://github.com/BerriAI/litellm/issues/33518
RUN echo "https://packages.wolfi.dev/os" >> /etc/apk/repositories

RUN for i in 1 2 3; do \
      apk upgrade --no-cache && break || sleep 5; \
    done && \
    for i in 1 2 3; do \
      apk add --no-cache bash openssl tzdata nodejs python-3.13 libsndfile libatomic libevent && break || sleep 5; \
    done
COPY --from=prisma-openssl-builder /runtime/ /
RUN ldconfig || true

# XDG_CACHE_HOME is intentionally left unset so it falls back to $HOME/.cache
# (/app/.cache, writable by the runtime uid). The prisma bake at the read-only
# /opt/prisma is anchored by PRISMA_BINARY_CACHE_DIR / PRISMA_CLI_PATH.
ENV PATH="/app/.venv/bin:${PATH}" \
    PYTHONPATH="/app" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/app \
    LITELLM_NON_ROOT=true \
    PRISMA_BINARY_CACHE_DIR=/opt/prisma/binaries \
    PRISMA_CLI_PATH=/opt/prisma/binaries/node_modules/.bin/prisma \
    PRISMA_CLI_QUERY_ENGINE_TYPE=binary \
    PRISMA_SKIP_POSTINSTALL_GENERATE=1 \
    PRISMA_HIDE_UPDATE_MESSAGE=1 \
    CHECKPOINT_DISABLE=1 \
    PRISMA_ENGINES_CHECKSUM_IGNORE_MISSING=1 \
    PRISMA_OFFLINE_MODE=true

# Copy only what runtime needs. The application is installed inside the venv; the
# rest of the builder's /app is source and build metadata that must not ship.
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/litellm/deploy/docker/docker-entrypoint.sh /app/docker-entrypoint.sh
COPY --from=builder /app/litellm/schema.prisma /app/litellm/schema.prisma
COPY --from=builder /app/litellm/schema.prisma /app/schema.prisma
COPY --from=builder /app/litellm/runtime/gateway /app/gateway
COPY --from=builder /app/litellm/proxy/prisma_migration.py /app/litellm/proxy/prisma_migration.py
# Prisma CLI + engines are baked under /opt/prisma, a fixed path every runtime
# uid can read and that no cache volume mount shadows. The binary query-engine
# type lets `prisma migrate deploy` run with no npm and no network access.
COPY --from=builder /opt/prisma /opt/prisma
COPY --from=builder /var/lib/litellm /var/lib/litellm

RUN sed -i 's/\r$//' /app/docker-entrypoint.sh && chmod +x /app/docker-entrypoint.sh && \
    mkdir -p /app/.cache /var/run/litellm && \
    chown -R 65532:0 /app /var/lib/litellm /var/run/litellm && \
    chmod -R g=u,g+w /app/.cache /var/lib/litellm /var/run/litellm && \
    PRISMA_PATH="$(python -c 'import os, prisma; print(os.path.dirname(prisma.__file__))')" && \
    PROXY_EXTRAS_PATH="$(python -c 'import os, litellm_proxy_extras; print(os.path.dirname(litellm_proxy_extras.__file__))')" && \
    chmod -R g=u,g+w "$PRISMA_PATH" "$PROXY_EXTRAS_PATH" && \
    chmod -R a+rX /opt/prisma && \
    test -x /opt/prisma/binaries/node_modules/.bin/prisma && \
    test -f /opt/prisma/binaries/node_modules/prisma/build/index.js && \
    ls /opt/prisma/binaries/node_modules/@prisma/engines/query-engine-* >/dev/null && \
    python -c "from prisma.client import BINARY_PATHS; paths = list(BINARY_PATHS.query_engine.values()); assert paths and all(p.startswith('/opt/prisma/') for p in paths), paths" && \
    python -c "from litellm.rust_bridge import _rust" && \
    python -c "import gateway.launch, litellm.runtime.backend.main" && \
    python -c "from litellm.llms.sap.chat.handler import _StreamParser; assert hasattr(_StreamParser, '_validate_chunk')"

USER 65532:65532

EXPOSE 4000/tcp

# Kyma overrides this with `command: [litellm]`; kept for standalone `docker run`.
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["--port", "4000"]
