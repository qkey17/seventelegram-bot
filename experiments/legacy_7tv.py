"""Historical Stage 1 metadata adapter for baseline tests and reproduction."""

import re

import requests

API_TEMPLATE = "https://api.7tv.app/v3/emote-sets/{set_id}"
EMOTE_API_TEMPLATES = (
    "https://api.7tv.app/v3/emotes/{emote_id}",
    "https://7tv.io/v3/emotes/{emote_id}",
)
CDN_BASE = "https://cdn.7tv.app/emote/{id}/{file}"


def extract_set_id(text: str):
    match = re.search(r"7tv\.app/emote-sets/([A-Za-z0-9]+)", text)
    return match.group(1) if match else None


def extract_emote_id(text: str):
    match = re.search(r"7tv\.app/emotes/([A-Za-z0-9]+)", text)
    return match.group(1) if match else None


def _fetch(urls):
    for url in urls:
        try:
            response = requests.get(url, timeout=20)
            response.raise_for_status()
            return response.json()
        except requests.RequestException:
            continue
    return None


def fetch_emote_list(set_id: str):
    return _fetch([API_TEMPLATE.format(set_id=set_id)])


def fetch_emote(emote_id: str):
    return _fetch(url.format(emote_id=emote_id) for url in EMOTE_API_TEMPLATES)


def get_best_file_info(files):
    return max((f for f in files if f.get("format") == "WEBP"), key=lambda f: f.get("size", 0), default=None)


def unwrap_emote(payload):
    if not isinstance(payload, dict):
        return None
    for key in ("data", "emote"):
        if isinstance(payload.get(key), dict):
            return payload[key]
    return payload if "host" in payload else None
