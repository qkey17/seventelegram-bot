"""Bounded 7TV metadata for the local editor."""
import asyncio
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json

from seven_tv.api import SevenTV, SevenTVError, parse_link

MAX_ITEMS = 1200


class EditorSevenTV(SevenTV):
    async def _set_page(self, target, page):
        result = await super()._set_page(target, page)
        total, self.version, _, _ = result
        if total > MAX_ITEMS:
            raise SevenTVError("set_too_large")
        return result


async def metadata(link, client, *, sources=None):
    try:
        target = parse_link(link)
        if target is None or target.kind != "set":
            raise SevenTVError("invalid_link")
        rows = []
        async with asyncio.timeout(40):
            async for page in client.pages(target):
                rows.extend(page.items)
        counts = Counter(item.id for item in rows)
        occurrences = Counter()
        items = []
        for item in rows:
            identity = (item.id,) if item.id and counts[item.id] == 1 else (item.id, item.name)
            key = sha256(json.dumps([identity, occurrences[identity]]).encode()).hexdigest()[:32]
            occurrences[identity] += 1
            if sources is not None:
                sources[key] = item
            items.append({"key": key, "emoteId": item.id, "name": item.name, "animated": item.animated,
                          "variants": [asdict(variant) for variant in item.variants], "error": item.error})
        stable = json.dumps(items, ensure_ascii=False, sort_keys=True).encode()
        return {"setId": target.id, "name": page.name or "Набор 7TV", "version": client.version,
                "fingerprint": sha256(stable).hexdigest(), "total": len(items), "items": items}
    finally:
        await client.close()
