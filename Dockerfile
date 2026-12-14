# 默认使用公共镜像。内网构建可用 --build-arg BASE_IMAGE=... 替换为已配置软件源的 Python 3.12 镜像。
ARG BASE_IMAGE=python:3.12-slim-bookworm
FROM ${BASE_IMAGE}
USER 0
WORKDIR /opt/umeko

ARG SYSTEM_DEPS=auto
ARG RPM_EXTRA_PACKAGES=""
COPY scripts/docker/install-system.sh /tmp/umeko-install-system.sh
RUN sh /tmp/umeko-install-system.sh && rm /tmp/umeko-install-system.sh

# 内网 PyPI 可传 PYPI_INDEX_URL 和 LOCK_MODE=resolve。含凭据的源配置只通过 BuildKit secret 注入。
ARG PYTHON=python3
ARG UV_VERSION=0.12.12
ARG LOCK_MODE=frozen
ARG PYPI_INDEX_URL=""
COPY pyproject.toml uv.lock ./
COPY scripts/docker/install-python.sh /tmp/umeko-install-python.sh
RUN --mount=type=secret,id=pip_conf --mount=type=secret,id=uv_config \
    sh /tmp/umeko-install-python.sh && rm /tmp/umeko-install-python.sh

COPY umeko/ ./umeko/
COPY scripts/start-backend.sh ./scripts/start-backend.sh
ARG BUILD_COMMIT=unknown
ARG BUILD_BRANCH=unknown
LABEL org.opencontainers.image.title="UmEkO" \
      org.opencontainers.image.revision="${BUILD_COMMIT}" \
      org.opencontainers.image.ref.name="${BUILD_BRANCH}"
ENV PATH="/opt/umeko/.venv/bin:${PATH}" \
    HOME=/var/lib/umeko PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    UMEKO_DATA_ROOT=/var/lib/umeko/data UMEKO_SKILL_DIR=/var/lib/umeko/skills \
    UMEKO_SEVENZIP_DIR=/var/lib/umeko/sevenzip
RUN python -m umeko.server.build_info \
    && mkdir -p /var/lib/umeko && chown 10001:10001 /var/lib/umeko

USER 10001:10001
EXPOSE 8080 9000
HEALTHCHECK --interval=30s --timeout=8s --start-period=30s --retries=3 \
    CMD ["python", "-c", "import http.client, sys; c = http.client.HTTPConnection('127.0.0.1', 8080, timeout=5); c.request('GET','/health'); status = c.getresponse().status; c.close(); sys.exit(status != 200)"]
CMD ["sh", "scripts/start-backend.sh"]
