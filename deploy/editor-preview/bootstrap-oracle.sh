#!/usr/bin/env bash
# Install only the dedicated acceptance stack on a host that already has required v2.
set -euo pipefail
umask 077
action=$1
upload=$2
[[ "$upload" =~ ^/var/tmp/7tg-editor-upload\.[a-zA-Z0-9]{8}$ ]]
[[ "$(realpath -e "$upload")" = "$upload" ]]
[[ $(id -u) = 0 ]]
app=/opt/7tg-editor-preview
data=/var/lib/7tg-editor-preview
conf=/etc/7tg-editor-preview
actor=seventg-editor-preview
unit=7tg-editor-preview.service
tunnel=7tg-editor-preview-tunnel.service
proxy=7tg-editor-preview-proxy
clean_pending() {
    printf 'Preview bootstrap stopped at line %s; inspect only the preview units.\n' "$1" >&2
}
trap 'clean_pending "$LINENO"' ERR
host_ok() {
    [[ $(awk '/^MemAvailable:/ {print $2}' /proc/meminfo) -ge 358400 ]]
    [[ $(df -B1 --output=avail /var/lib | tail -1) -ge $((20 * 1024**3)) ]]
    for service in 7tg.service tdb.service tdb-local-bot-api.service; do
        systemctl is-active --quiet "$service"
    done
    [[ $(awk -F= '$1=="TG7_RESOURCE_PROTOCOL" {print $2}' /etc/7tg/resource.env) = v2 ]]
}
case "$action" in
bootstrap)
    host_ok
    for path in "$app" "$data" "$conf" "/etc/systemd/system/$unit" "/etc/systemd/system/$tunnel" "/etc/systemd/system/$proxy.socket" "/etc/systemd/system/$proxy.service"; do
        test ! -e "$path" && test ! -L "$path"
    done
    ! id "$actor" >/dev/null 2>&1
    id="$(tr -d '\r\n' < "$upload/app.sha256")"
    [[ "$id" =~ ^[a-f0-9]{64}$ ]]
    [[ $(sha256sum "$upload/app.zip" | cut -d' ' -f1) = "$id" ]]
    [[ $(sha256sum "$upload/cloudflared" | cut -d' ' -f1) = 758796d8fdea3c095a6899865e50a7a80b99d12d63a6e0e881ac14dcb1da51c2 ]]
    getent group tcd-7tg >/dev/null
    useradd --system --user-group --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin "$actor"
    install -d -m 0755 "$app" "$app/tools" "$app/releases"
    install -d -m 0700 "$conf" "$data"
    install -m 0600 "$upload/test-token" "$conf/telegram-token"
    install -m 0600 "$upload/test-owner" "$conf/owner"
    install -m 0755 "$upload/cloudflared" "$app/tools/cloudflared"
    fallocate -l 512M "$app/work.ext4"
    mkfs.ext4 -q -F -m 0 "$app/work.ext4"
    mount -o loop,nosuid,nodev,noexec "$app/work.ext4" "$data"
    mountpoint -q "$data"
    chown "$actor:$actor" "$data"
    chmod 0700 "$data"
    install -d -o "$actor" -g "$actor" -m 0700 "$data/tmp"
    install -d -o "$actor" -g "$actor" -m 0750 "$app/releases/$id"
    install -o "$actor" -g "$actor" -m 0600 "$upload/app.zip" "$app/releases/$id/bundle.zip"
    sudo -n -u "$actor" -- sh -eu -c '
        cd "$1"
        umask 022
        /usr/bin/python3 -I -m zipfile -e bundle.zip .
        rm bundle.zip
        /usr/bin/python3 -I -m venv .venv
        .venv/bin/python -I -m pip --isolated install --no-index --no-deps --require-hashes --find-links wheels -r deploy/runtime-lock.txt
        .venv/bin/python -I -m pip --isolated check
        .venv/bin/python -I deploy/prepare-media.py --help >/dev/null
        chmod 0755 .media/bin/ffmpeg .media/bin/ffprobe
        (cd .media/bin && sha256sum --check SHA256SUMS)
    ' sh "$app/releases/$id"
    chown -hR root:"$actor" "$app/releases/$id"
    chmod 0750 "$app/releases/$id"
    ln -s "releases/$id" "$app/current"
    install -m 0644 "$upload/$unit" "$upload/$tunnel" "$upload/$proxy.socket" "$upload/$proxy.service" /etc/systemd/system/
    systemd-analyze verify "/etc/systemd/system/$unit" "/etc/systemd/system/$tunnel" "/etc/systemd/system/$proxy.socket" "/etc/systemd/system/$proxy.service"
    systemctl daemon-reload
    systemctl start "$tunnel"
    ;;
activate)
    host_ok
    origin=$3
    [[ "$origin" =~ ^https://[a-z0-9-]+\.trycloudflare\.com$ ]]
    origin_now="$(journalctl -u "$tunnel" -b -o cat --no-pager | grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' | tail -1)"
    [[ "$origin_now" = "$origin" ]]
    printf 'TG7_EDITOR_ORIGIN=%s\n' "$origin" > "$conf/app.env"
    chmod 0600 "$conf/app.env"
    systemctl start "$unit"
    ;;
*)
    exit 2
    ;;
esac
