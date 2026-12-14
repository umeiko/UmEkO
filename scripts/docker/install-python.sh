#!/bin/sh
set -eu

if [ -n "${PYPI_INDEX_URL:-}" ]; then
    export PIP_INDEX_URL="$PYPI_INDEX_URL" UV_DEFAULT_INDEX="$PYPI_INDEX_URL"
fi
if [ -f /run/secrets/pip_conf ]; then
    export PIP_CONFIG_FILE=/run/secrets/pip_conf
fi
if [ -f /run/secrets/uv_config ]; then
    export UV_CONFIG_FILE=/run/secrets/uv_config
fi
case "$LOCK_MODE" in
    frozen) set -- --frozen ;;
    resolve)
        # Resolve entirely against the configured indexes, without reusing external lock URLs.
        rm -f uv.lock
        set --
        ;;
    *) echo 'LOCK_MODE must be frozen or resolve.' >&2; exit 1 ;;
esac

"$PYTHON" -m pip install --no-cache-dir --disable-pip-version-check --no-deps \
    --target /tmp/umeko-uv "uv==$UV_VERSION"
UV_PYTHON_DOWNLOADS=never UV_PROJECT_ENVIRONMENT=/opt/umeko/.venv \
    /tmp/umeko-uv/bin/uv sync --no-cache --python "$(command -v "$PYTHON")" \
    --no-default-groups --no-install-project --extra server --extra browser --extra postgres --extra obs "$@"
if [ "$LOCK_MODE" = resolve ]; then
    rm -f uv.lock
fi
rm -rf /tmp/umeko-uv
