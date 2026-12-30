# syntax=docker/dockerfile:1@sha256:ecfaec9ed6d810b56388c508f4121597bfbba70d41a6dfeee4d8cad5f295fc32
ARG BUILDARCH
FROM scratch AS vp-amd64
ADD --checksum=sha256:ea1b6dd803acc9c4dc4cf61725f62935e926a60925d4f60ff1d77bdd058d4c4d https://github.com/voidzero-dev/vite-plus/releases/download/v1.12.0/vp-x86_64-unknown-linux-gnu.tar.gz /vp.tar.gz
FROM scratch AS vp-arm64
ADD --checksum=sha256:3c0cbc1ea8105ed47a0e06ce4d05113851a1775cf836286a0fb86f3c20947ff8 https://github.com/voidzero-dev/vite-plus/releases/download/v1.12.0/vp-aarch64-unknown-linux-gnu.tar.gz /vp.tar.gz
FROM vp-${BUILDARCH} AS vp-bin

FROM --platform=$BUILDPLATFORM node:26.15.1-bookworm-slim@sha256:91800df00693b328158b9ed5ed77eb28d63afdba500fed37789eed57dc17e214 AS frontend
COPY --from=vp-bin /vp.tar.gz /tmp/vp.tar.gz
RUN mkdir /opt/vp && tar -xzf /tmp/vp.tar.gz -C /opt/vp
ENV PATH="/opt/vp:${PATH}"
WORKDIR /web
RUN vp env off
COPY web/package.json web/pnpm-lock.yaml web/pnpm-workspace.yaml ./
RUN vp install --frozen-lockfile
COPY web/ ./
# Bound native checker concurrency independently of the build host CPU count.
RUN GOMAXPROCS=2 GOMEMLIMIT=512MiB RAYON_NUM_THREADS=2 vp check && vp test run && vp build

# CI overrides this stage with the already tested build via --build-context webui=web/dist.
FROM scratch AS webui
COPY --from=frontend /web/dist/ /

FROM python:3.12-slim@sha256:78387bc3881b8273120a12ebe6c1ab22b018ccc2c9adf565ae1ac9b536e184ea AS runtime
WORKDIR /app
ENV CODEBUDDY_AUTH_DIR=/data/auth
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.txt
COPY VERSION ./
COPY client_versions.json ./
COPY converter.py ./
COPY app/ ./app/
COPY --from=webui / ./web/dist/
# Where the image came from; the Updates page warns when an edge (main) image installs a release.
ARG BUILD_CHANNEL=local
ARG BUILD_COMMIT=
RUN printf '{"channel": "%s", "commit": "%s", "version": "%s"}' "$BUILD_CHANNEL" "$BUILD_COMMIT" "$(cat VERSION)" > build.json
EXPOSE 8787
# Listen on container interfaces; host port mapping controls external access.
ENV CODEBUDDY2API_ALLOW_OPEN_NOAUTH=true
CMD ["python3", "converter.py", "--host", "0.0.0.0", "--port", "8787", "--skip-check", "--desensitize"]
