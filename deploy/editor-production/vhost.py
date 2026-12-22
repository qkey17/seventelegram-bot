"""Render only the named 7TG virtual host, separately from neighbor configurations."""
import argparse
import re


def render(host, *, tls):
    if (len(host) > 127 or not re.fullmatch(
        r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?", host
    )):
        raise ValueError("Provide the canonical lower-case DNS name")
    redirect = f"return 308 https://{host}$request_uri;" if tls else "return 404;"
    plain = f"""server {{
    listen 80;
    server_name {host};
    access_log off;
    location ^~ /.well-known/acme-challenge/ {{
        root /var/lib/7tg-editor-acme;
        default_type text/plain;
        try_files $uri =404;
    }}
    location / {{ {redirect} }}
}}
"""
    if not tls:
        return plain
    return plain + f"""
limit_req_zone $binary_remote_addr zone=tg7_editor_requests:1m rate=8r/s;
limit_conn_zone $binary_remote_addr zone=tg7_editor_connections:1m;
server {{
    listen 443 ssl;
    server_name {host};
    ssl_certificate /etc/letsencrypt/live/7tg-editor/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/7tg-editor/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    add_header Strict-Transport-Security "max-age=86400" always;
    access_log off;
    client_max_body_size 12m;
    client_body_timeout 15s;
    limit_req zone=tg7_editor_requests burst=32 nodelay;
    limit_req_status 429;
    limit_conn tg7_editor_connections 12;
    limit_conn_status 429;
    location / {{
        proxy_pass http://127.0.0.1:18843;
        proxy_http_version 1.1;
        proxy_set_header Connection close;
        proxy_set_header Host $http_host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_request_buffering off;
        proxy_buffering off;
        proxy_connect_timeout 3s;
        proxy_read_timeout 75s;
    }}
}}
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("host")
    parser.add_argument("--tls", action="store_true")
    options = parser.parse_args()
    print(render(options.host, tls=options.tls), end="")
