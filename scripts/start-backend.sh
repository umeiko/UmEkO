#!/bin/sh
set -eu
umask 077

if [ "${UMEKO_ADMIN_ENABLED:-true}" = false ]; then
    set -- --no-admin
else
    : "${UMEKO_ADMIN_USERNAME:?Supply the bootstrap administrator name through the runtime environment}"
    : "${UMEKO_ADMIN_PASSWORD:?Supply the bootstrap password through the runtime secret store}"
    set -- --admin-host 0.0.0.0 --admin-port 9000
fi
exec python -m umeko.server --host 0.0.0.0 --port 8080 \
    --workspace-root /var/lib/umeko/output "$@"
