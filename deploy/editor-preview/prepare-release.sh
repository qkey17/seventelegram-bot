#!/usr/bin/env bash
# Prepare one immutable candidate with a verified capsule and offline wheels.
set -euo pipefail
umask 077
[[ $(id -u) = 0 ]]
archive=$1
digest=$2
[[ "$archive" =~ ^/var/tmp/7tg-editor-upload\.[a-zA-Z0-9]{8}/candidate\.zip$ ]]
[[ "$(realpath -e "$archive")" = "$archive" ]]
[[ "$digest" =~ ^[a-f0-9]{64}$ && $(sha256sum "$archive" | cut -d' ' -f1) = "$digest" ]]
root=/opt/7tg-editor-preview
actor=seventg-editor-preview
release="$root/releases/$digest"
[[ -d "$root/releases" && ! -e "$release" && ! -L "$release" ]]
install -d -o "$actor" -g "$actor" -m 0750 "$release"
install -m 0600 -o "$actor" -g "$actor" "$archive" "$release/bundle.zip"
systemd-run --quiet --wait --pipe --collect --unit=7tg-editor-preview-prepare \
    -p "User=$actor" -p "WorkingDirectory=$release" -p PrivateNetwork=yes \
    -p NoNewPrivileges=yes -p ProtectSystem=strict -p "ReadWritePaths=$release" -p ProtectHome=yes \
    -p CPUQuota=50% -p MemoryHigh=96M -p MemoryMax=128M -p MemorySwapMax=0 -p TasksMax=16 -p RuntimeMaxSec=150s \
    /usr/bin/bash -eu -c '
        umask 022
        /usr/bin/python3 -I -m zipfile -e bundle.zip .
        rm bundle.zip
        /usr/bin/python3 -I -m venv .venv
        .venv/bin/python -I -m pip --isolated install --no-cache-dir --no-index --no-deps --require-hashes \
            --find-links wheels -r deploy/runtime-lock.txt
        .venv/bin/python -I -m pip --isolated check
        chmod 0755 .media/bin/ffmpeg .media/bin/ffprobe
        (cd .media/bin && sha256sum --check SHA256SUMS)
        .venv/bin/python -s -B -c "import editor.preview; import editor.server"
    '
chown -hR root:"$actor" "$release"
chmod 0750 "$release"
