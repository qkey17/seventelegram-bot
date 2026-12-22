#!/usr/bin/env bash
# Switch between sealed, locally installed preview releases only.
set -euo pipefail
umask 077
root=/opt/7tg-editor-preview
config=/etc/7tg-editor-preview/app.env
socket=/run/7tg-editor-preview/http.sock
unit=7tg-editor-preview.service
[[ $(id -u) = 0 && -d "$root/releases" && -f "$config" ]]
exec 9>"$root/.release.lock"
flock -x 9
origin="$(awk -F= '$1=="TG7_EDITOR_ORIGIN"{print $2}' "$config")"
[[ "$origin" =~ ^https://[a-z0-9-]+\.trycloudflare\.com$ ]]

selector() {
    local name="$1"
    [[ "$name" =~ ^releases/[a-f0-9]{64}$ ]]
    [[ "$(realpath -e "$root/$name")" = "$root/$name" ]]
    [[ "$(stat -c %U "$root/$name")" = root ]]
    test -x "$root/$name/.venv/bin/python"
    test -x "$root/$name/.media/bin/ffmpeg"
    test -f "$root/$name/editor/preview.py"
}

atomic() {
    local destination="$1" selected="$2" staging="$root/.$1.next"
    rm -f -- "$staging"
    ln -s -- "$selected" "$staging"
    mv -Tf -- "$staging" "$root/$destination"
}

ready() {
    systemctl is-active --quiet "$unit" &&
        curl -fsS --max-time 5 --unix-socket "$socket" -H "Host: ${origin#https://}" http://localhost/readyz |
        grep -qx '{"ready": true}'
}

restore() {
    local original
    read -r original < "$root/.transaction"
    selector "$original"
    systemctl stop "$unit"
    atomic current "$original"
    systemctl reset-failed "$unit" || :
    systemctl start "$unit"
    ready
    rm -- "$root/.transaction"
}

case "${1:-}" in
recover)
    [[ -f "$root/.transaction" ]] || exit 0
    restore
    ;;
switch|rollback)
    [[ ! -e "$root/.transaction" ]]
    current="$(readlink "$root/current")"
    if [[ "$1" = rollback ]]; then
        target="$(readlink "$root/previous")"
    else
        target="releases/${2:?expected release digest}"
    fi
    selector "$current"
    selector "$target"
    [[ "$current" != "$target" ]] || exit 0
    printf '%s\n' "$current" > "$root/.transaction.new"
    mv -T -- "$root/.transaction.new" "$root/.transaction"
    sync -f "$root"
    systemctl stop "$unit"
    atomic current "$target"
    if systemctl start "$unit" && ready; then
        atomic previous "$current"
        rm -- "$root/.transaction"
        sync -f "$root"
    else
        restore
        exit 1
    fi
    ;;
*)
    exit 2
    ;;
esac
