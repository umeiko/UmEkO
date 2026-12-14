#!/bin/sh
# Build only. Image publication and deployment are owned by the calling pipeline.
# 内网流水线可注入 BASE_IMAGE、PYPI_INDEX_URL、LOCK_MODE 和 BUILD_NETWORK，无需改仓库中的默认值。
set -eu
cd "$(dirname "$0")/.."
commit=${BUILD_COMMIT:-$(git rev-parse HEAD)}
branch=${BUILD_BRANCH:-$(git branch --show-current)}
image=${UMEKO_IMAGE:-${SERVICE_NAME:-umeko}:${EDEVOPS_TIMESTAMP:-$commit}}
set -- --network="${BUILD_NETWORK:-default}" -t "$image" \
    --build-arg "BUILD_COMMIT=$commit" --build-arg "BUILD_BRANCH=${branch:-detached}"
if [ "${NO_CACHE:-true}" = true ]; then
    set -- "$@" --no-cache
fi
for key in BASE_IMAGE SYSTEM_DEPS RPM_EXTRA_PACKAGES PYTHON UV_VERSION LOCK_MODE PYPI_INDEX_URL; do
    if printenv "$key" >/dev/null; then
        set -- "$@" --build-arg "$key"
    fi
done
if [ -n "${PIP_CONF_FILE:-}" ]; then
    set -- "$@" --secret "id=pip_conf,src=$PIP_CONF_FILE"
fi
if [ -n "${UV_CONFIG_FILE:-}" ]; then
    set -- "$@" --secret "id=uv_config,src=$UV_CONFIG_FILE"
fi
exec docker build "$@" .
