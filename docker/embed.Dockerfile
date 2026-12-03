# Warm server-side embedder image (see embed-service.py). A small Python service
# that keeps ONE ONNX sentence encoder resident and:
#   - embeds the reader's semantic-search query on request (POST /api/sem/embed),
#     so the browser downloads NO model (the old ~120 MB per-visitor load is gone);
#   - (re-)embeds each CRAWLED page's sections in the background, writing the served
#     dist/<rcp|eu>/<slug>.vec.json sidecars (never the frozen 2022 baseline).
# Caddy reverse-proxies /api/sem/* to it; it is NOT published to the host. Kept in a
# SEPARATE container from the read-only web server, like the refresh service, and
# given only narrow writable mounts (dist/rcp, dist/eu). Build context is the repo
# root (see compose), so the root .dockerignore keeps data/dist/models out of it.
# Stays on 3.14 while refresh.Dockerfile is on 3.15: onnxruntime ships no cp315 wheel yet
# (checked 2026-12-03, up to 1.32.0). Bump once it does, and ignore dependabot until then.
FROM python:3.15.2-slim

# These mirror the PEP 723 dependency header of embed-service.py, which is the source
# of truth for WHICH packages; if you change the deps there, change them here too.
# The versions are pinned here (what uv resolved for Python 3.14 when pinned) so a
# rebuild is reproducible. onnxruntime is pinned in the PEP 723 headers too
# (embed-service.py, onnx_embed.py, and embed-rcp.py's onnxruntime-gpu): the offline
# pre-bake and this service must run the same runtime so their vectors agree. onnxruntime +
# tokenizers run the int8 jina-embeddings-v5 encoder WITHOUT torch (a ~300 MB image, not ~2 GB);
# lxml + brotli are pulled in via build.py (section_chunks parses HTML, compress()
# writes the .br sibling). The model itself is NOT baked: it is mounted read-only from
# the host ./models at runtime (scripts/download-model.sh fetches it), so it stays out of the
# image and out of the .dockerignore-excluded build context.
# apt upgrade: the python base image lags behind Debian security fixes.
# pip is only needed at build time: uninstalling it drops its vendored urllib3/msgpack/setuptools (trivy HIGHs).
RUN apt-get update && apt-get upgrade -y && rm -rf /var/lib/apt/lists/* \
 && pip install --no-cache-dir onnxruntime==1.31.0 tokenizers==0.23.3 numpy==2.5.4 \
    lxml==6.1.3 brotli==1.2.1 loguru==0.7.3 click==8.5.0 \
 && pip uninstall -y pip

WORKDIR /app
# The service imports build.py (section_chunks / quantize / overlay readers /
# compress / write_vec_json) and onnx_embed.py (the warm encoder) by path. build.py
# imports the shared bdpm.py, and renders nothing here but reads src/rcp.html lazily
# in code paths we don't hit; ship it anyway for parity/safety with the refresh
# image. These sources live in src/ in the repo; we COPY them into ./src/ so the
# container mirrors the repo layout (build.py's ROOT = parent's parent = /app, with
# data/dist/models mounted at /app/...). Everything else is bind-mounted by compose.
COPY src/build.py src/bdpm.py src/onnx_embed.py src/embed-service.py src/svc_http.py ./src/
COPY src/rcp.html ./src/rcp.html

# Read-only rootfs at runtime: don't try to write .pyc; log unbuffered so lines reach
# `docker logs` immediately.
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

# Stamp the git commit this image was built from, so deploy.sh can read it back off
# the running container and confirm the VPS runs current code (same rationale as
# refresh.Dockerfile). Declared late so a SHA change only rebuilds this trivial
# metadata layer, never the pip-install / COPY layers above.
ARG GIT_SHA=unknown
LABEL git.sha=$GIT_SHA

EXPOSE 8461
# Listen on all interfaces so Caddy (same compose network) can reach it; it is NOT
# published to the host (see compose: no ports:), only reachable via the proxy.
CMD ["python", "src/embed-service.py", "--host", "0.0.0.0", "--port", "8461"]
