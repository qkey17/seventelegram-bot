"""The small Bot API surface used by the publication worker."""
from dataclasses import dataclass
from hashlib import sha256
import httpx
import re


@dataclass(frozen=True)
class ApiFailure(Exception):
    kind: str
    seconds: int = 0


class Telegram:
    def __init__(self, token, *, transport=None):
        self.url = f"https://api.telegram.org/bot{token}/"
        self.files = f"https://api.telegram.org/file/bot{token}/"
        self.client = httpx.Client(timeout=httpx.Timeout(12, connect=6), follow_redirects=False,
                                   trust_env=False, transport=transport)

    def close(self):
        self.client.close()

    def call(self, method, fields=None, *, raw=None):
        try:
            if raw is None:
                response = self.client.post(self.url + method, json=fields or {})
            else:
                mime, extension, content = raw
                response = self.client.post(self.url + method, data=fields,
                                            files={"sticker": ("emoji." + extension, content, mime)})
            answer = response.json()
        except (httpx.HTTPError, ValueError):
            raise ApiFailure("ambiguous") from None
        if not isinstance(answer, dict) or response.status_code >= 500:
            raise ApiFailure("ambiguous")
        if response.is_success and answer.get("ok") is True and "result" in answer:
            return answer["result"]
        if response.status_code == 429:
            parameters = answer.get("parameters")
            retry = parameters.get("retry_after") if isinstance(parameters, dict) else None
            raise ApiFailure("retry", retry if type(retry) is int and retry > 0 else 5)
        if method == "createNewStickerSet" and response.status_code == 400 and answer.get("ok") is False:
            description = str(answer.get("description", "")).lower().replace("_", " ")
            if "name" in description:
                if "occupied" in description or "taken" in description or "already" in description:
                    raise ApiFailure("publication_taken")
                if "invalid" in description or "short" in description or "long" in description:
                    raise ApiFailure("publication_name")
        if method == "getStickerSet" and response.status_code == 400:
            description = str(answer.get("description", "")).casefold()
            if "stickerset_invalid" in description or "sticker set not found" in description:
                raise ApiFailure("missing")
        if response.status_code in {400, 401, 403, 404} and answer.get("ok") is False:
            raise ApiFailure("rejected")
        raise ApiFailure("ambiguous")

    def notify(self, owner, text):
        reply = self.call("sendMessage", {"chat_id": owner, "text": text,
                                         "link_preview_options": {"is_disabled": True}})
        if not isinstance(reply, dict) or not isinstance(reply.get("message_id"), int):
            raise ApiFailure("ambiguous")

    def profile(self):
        me = self.call("getMe")
        if not isinstance(me, dict) or not me.get("is_bot") or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", me.get("username", "")):
            raise ValueError("Invalid publication bot profile")
        return me

    def upload(self, owner, fmt, content):
        media = {"png": ("static", "image/png"), "webp": ("static", "image/webp"), "webm": ("video", "video/webm")}
        sticker_format, mime = media[fmt]
        result = self.call("uploadStickerFile", {"user_id": str(owner), "sticker_format": sticker_format},
                           raw=(mime, fmt, content))
        if not isinstance(result, dict) or not all(isinstance(result.get(k), str) and 0 < len(result[k]) <= 512
                                                   for k in ("file_id", "file_unique_id")):
            raise ApiFailure("ambiguous")
        return result["file_id"], result["file_unique_id"]

    def write(self, owner, part, entry):
        slug, title = part["slug"], part["title"]
        sticker = {"sticker": entry["file_id"], "emoji_list": entry["labels"],
                   "format": "video" if entry["format"] == "webm" else "static"}
        fields = {"user_id": owner, "name": slug}
        if part["count"]:
            fields.update(sticker=sticker)
            method = "addStickerToSet"
        else:
            fields.update(title=title, sticker_type="custom_emoji", stickers=[sticker])
            method = "createNewStickerSet"
        if self.call(method, fields) is not True:
            raise ApiFailure("ambiguous")

    def read(self, slug):
        try:
            result = self.call("getStickerSet", {"name": slug})
        except ApiFailure as exc:
            if exc.kind == "missing":
                return None
            raise
        if not isinstance(result, dict) or not isinstance(result.get("stickers"), list):
            raise ApiFailure("ambiguous")
        return result

    def video_digest(self, sticker):
        try:
            info = self.call("getFile", {"file_id": sticker["file_id"]})
            if not isinstance(info, dict):
                return None
            route = info.get("file_path", "")
            if not isinstance(route, str) or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", route) or ".." in route:
                return None
            with self.client.stream("GET", self.files + route, headers={"Accept-Encoding": "identity"}) as response:
                if (not response.is_success or response.headers.get("Content-Encoding", "identity") != "identity"
                        or int(response.headers.get("Content-Length", "0")) > 65_000):
                    return None
                digest, size = sha256(), 0
                for chunk in response.iter_raw(chunk_size=16_384):
                    size += len(chunk)
                    if size > 65_000:
                        return None
                    digest.update(chunk)
                return digest.hexdigest() if size else None
        except (httpx.HTTPError, KeyError, ValueError):
            return None
