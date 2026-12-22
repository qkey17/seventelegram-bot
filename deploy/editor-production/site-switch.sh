#!/usr/bin/env bash
# Commit one reviewed site configuration. Revert on failed config check/reload.
set -euo pipefail
umask 077
[[ $(id -u) = 0 ]]
action=${1:?apply or rollback}
# Keep the existing IP virtual host first for connections without SNI.
file=/etc/nginx/sites-enabled/zzzz-7tg-editor.conf
backup=/etc/nginx/7tg-editor.previous
exec 9>/run/lock/7tg-editor-nginx
flock -x 9
[[ ! -L "$file" && ! -L "$backup" ]]
tmp=$(mktemp /etc/nginx/.7tg-editor.XXXXXXXX)
old=$(mktemp /etc/nginx/.7tg-editor.XXXXXXXX)
trap 'rm -f -- "$tmp" "$old"' EXIT
exists=0
if [[ -f "$file" ]]; then
    cp -- "$file" "$old"
    exists=1
fi
if [[ "$action" = apply ]]; then
    install -m 0644 -- "${2:?reviewed configuration}" "$tmp"
    mv -T -- "$tmp" "$file"
elif [[ "$action" = rollback && -f "$backup" ]]; then
    if [[ -s "$backup" ]]; then
        install -m 0644 -- "$backup" "$tmp"
        mv -T -- "$tmp" "$file"
    else
        rm -f -- "$file"
    fi
else
    exit 2
fi
if nginx -t && systemctl reload nginx; then
    if [[ "$action" = apply ]]; then
        install -m 0600 -- "$old" "$backup"
    fi
else
    if ((exists)); then
        mv -T -- "$old" "$file"
    else
        rm -f -- "$file"
    fi
    nginx -t && systemctl reload nginx
    exit 1
fi
