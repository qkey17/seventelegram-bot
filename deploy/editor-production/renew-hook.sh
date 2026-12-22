#!/bin/sh
# Deploy hook attached only to the certificate lineage of the editor.
set -eu
test "${RENEWED_LINEAGE:-}" = /etc/letsencrypt/live/7tg-editor || exit 0
/usr/sbin/nginx -t
/usr/bin/systemctl reload nginx
