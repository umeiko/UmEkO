#!/bin/sh
set -eu

case "${SYSTEM_DEPS:-auto}" in
    auto)
        if command -v apt-get >/dev/null; then
            SYSTEM_DEPS=apt
        elif command -v yum >/dev/null || command -v dnf >/dev/null; then
            SYSTEM_DEPS=rpm
        else
            echo 'Unsupported package manager. Use a prepared image and SYSTEM_DEPS=preinstalled.' >&2
            exit 1
        fi
        ;;
esac

case "$SYSTEM_DEPS" in
    apt)
        # Official slim images ship Debian archive URIs using HTTP.
        if [ -f /etc/apt/sources.list.d/debian.sources ]; then
            sed -i 's|http://deb.debian.org/|https://deb.debian.org/|g' /etc/apt/sources.list.d/debian.sources
        fi
        apt-get -o Acquire::Retries=3 update
        DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=3 install -y --no-install-recommends \
            ca-certificates 7zip fonts-noto-cjk fonts-liberation fontconfig \
            libasound2 libatk-bridge2.0-0 libatk1.0-0 libatspi2.0-0 libcairo2 libcups2 libdbus-1-3 \
            libdrm2 libgbm1 libglib2.0-0 libnspr4 libnss3 libpango-1.0-0 libx11-6 libxcb1 \
            libxcomposite1 libxdamage1 libxext6 libxfixes3 libxkbcommon0 libxrandr2
        rm -rf /var/lib/apt/lists/*
        ;;
    rpm)
        manager=$(command -v yum || command -v dnf)
        # Extra package names are supplied by the distribution, e.g. a CJK font or 7-Zip.
        set -f
        "$manager" -y install ca-certificates fontconfig nss nspr dbus-libs atk at-spi2-atk at-spi2-core \
            alsa-lib libdrm mesa-libgbm libX11 libXcomposite libXdamage libXext libXfixes libXrandr \
            libxcb libxkbcommon cups-libs cairo pango ${RPM_EXTRA_PACKAGES:-}
        "$manager" clean all
        ;;
    preinstalled) ;;
    *) echo 'SYSTEM_DEPS must be auto, apt, rpm or preinstalled.' >&2; exit 1 ;;
esac
