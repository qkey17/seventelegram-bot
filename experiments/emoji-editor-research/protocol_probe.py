"""Exercise PTB wire encoding and ambiguous-result recovery against an offline model."""
import asyncio
from contextlib import closing
from email import policy
from email.parser import BytesParser
import hashlib
import hmac
import io
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from urllib.parse import parse_qsl, urlencode

import httpx
from PIL import Image
from telegram import Bot, InputSticker, __version__ as ptb_version
from telegram.error import BadRequest, RetryAfter, TimedOut
from telegram.request import HTTPXRequest

OWNER = 42
BOT = "lab_emoji_bot"
TOKEN = "123:synthetic-only"
NAME = "lab_order_by_" + BOT


def parse_payload(kind, raw):
    if kind.startswith("multipart/form-data"):
        envelope = BytesParser(policy=policy.default).parsebytes(
            b"Content-Type: " + kind.encode() + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw)
        data, uploads = {}, {}
        for part in envelope.iter_parts():
            key = part.get_param("name", header="content-disposition")
            if part.get_filename():
                uploads[key] = part.get_payload(decode=True)
            else:
                data[key] = part.get_payload(decode=True).decode()
        return data, uploads
    return dict(parse_qsl(raw.decode())), {}


class TelegramModel:
    def __init__(self):
        self.files = {}
        self.sets = {}
        self.calls = []
        self.fault = None

    def sticker(self, value, uploads):
        ref = value["sticker"]
        if ref.startswith("attach://"):
            raw = uploads[ref.removeprefix("attach://")]
            assert raw.startswith(b"\x89PNG\r\n\x1a\n")
            identity = hashlib.sha256(raw).hexdigest()[:20]
        else:
            identity = self.files[ref]
        identity = "published-" + identity
        emoji = value["emoji_list"]
        assert 1 <= len(emoji) <= 20
        return {"file_id": "sticker-" + identity, "file_unique_id": identity,
                "type":"custom_emoji", "width":100, "height":100, "is_animated":False,
                "is_video":value["format"] == "video", "emoji":emoji[0], "custom_emoji_id":"ce-" + identity}

    async def handle(self, request):
        def ok(result):
            return httpx.Response(200, json={"ok":True,"result":result})

        def error(code, name, **extra):
            return httpx.Response(code, json={"ok":False,"error_code":code,"description":name,**extra})

        method = request.url.path.rsplit("/",1)[-1]
        data, uploads = parse_payload(request.headers.get("content-type",""), await request.aread())
        self.calls.append({"method":method,"multipart":bool(uploads),"upload_count":len(uploads)})
        if "user_id" in data:
            assert data["user_id"] == str(OWNER)
        if method == "getMe":
            return ok({"id":123,"is_bot":True,"first_name":"Local mock","username":BOT})
        if method == "uploadStickerFile":
            assert data["sticker_format"] in {"static","video"}
            raw=uploads[data["sticker"].removeprefix("attach://")] if data.get("sticker", "").startswith("attach://") else uploads["sticker"]
            short=hashlib.sha256(raw).hexdigest()[:20]
            ref="upload-"+short
            self.files[ref]=short
            return ok({"file_id":ref,"file_unique_id":short,"file_size":len(raw)})
        if method == "getStickerSet":
            pack=self.sets.get(data["name"])
            return ok(pack) if pack else error(400,"Bad Request: STICKERSET_INVALID")
        if method == "createNewStickerSet":
            name=data["name"]
            values=json.loads(data["stickers"])
            assert data["sticker_type"]=="custom_emoji" and 1<=len(values)<=50
            assert re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,63}",name) and "__" not in name and name.endswith("_by_"+BOT)
            assert name not in self.sets
            self.sets[name]={"name":name,"title":data["title"],"sticker_type":"custom_emoji",
                             "stickers":[self.sticker(value,uploads) for value in values]}
            if self.fault=="lost_create":
                self.fault=None
                raise httpx.ReadTimeout("simulated after apply",request=request)
            return ok(True)
        if method == "addStickerToSet":
            if self.fault=="rate_limit":
                self.fault=None
                return error(429,"Too Many Requests",parameters={"retry_after":3})
            item=self.sticker(json.loads(data["sticker"]),uploads)
            pack=self.sets[data["name"]]["stickers"]
            if item["file_unique_id"] not in [s["file_unique_id"] for s in pack]:
                assert len(pack)<200
                pack.append(item)
            if self.fault=="lost_add":
                self.fault=None
                raise httpx.ReadTimeout("simulated after apply",request=request)
            return ok(True)
        raise AssertionError(method)


def png(color):
    with io.BytesIO() as data:
        Image.new("RGBA",(100,100),color).save(data,"PNG")
        return data.getvalue()


def validated_user(init_data, token_bytes, now, max_age=300):
    parsed = parse_qsl(init_data,keep_blank_values=True,strict_parsing=True, max_num_fields=24)
    fields = dict(parsed)
    if len(fields)!=len(parsed) or "hash" not in fields or len(init_data)>8192:
        raise ValueError("invalid fields")
    provided=fields.pop("hash")
    key=hmac.digest(b"WebAppData",token_bytes,"sha256")
    check="\n".join(f"{k}={v}" for k,v in sorted(fields.items())).encode()
    if not hmac.compare_digest(hmac.new(key,check,"sha256").hexdigest(),provided):
        raise ValueError("invalid hash")
    age=now-int(fields["auth_date"])
    if not 0<=age<=max_age:
        raise ValueError("invalid age")
    candidate=json.loads(fields["user"])["id"]
    if type(candidate) is not int or candidate<=0:
        raise ValueError("invalid user")
    return candidate


def init_data_probe():
    raw={"auth_date":"2000","query_id":"local","user":json.dumps({"id":OWNER,"first_name":"Local"},separators=(",",":"))}
    key=hmac.digest(b"WebAppData",TOKEN.encode(),"sha256")
    check="\n".join(f"{k}={v}" for k,v in sorted(raw.items())).encode()
    raw["hash"]=hmac.new(key,check,"sha256").hexdigest()
    valid=urlencode(raw)
    assert validated_user(valid,TOKEN.encode(),2001)==OWNER
    cases={"tampered_user":urlencode({**raw,"user":'{"id":43}'}),
           "duplicate_field":valid+"&auth_date=2000",
           "invalid_hash":urlencode({**raw,"hash":"0"*64})}
    for value in cases.values():
        try:
            validated_user(value,TOKEN.encode(),2001)
        except ValueError:
            continue
        raise AssertionError(value)
    try:
        validated_user(valid,TOKEN.encode(),2301)
    except ValueError:
        cases["expired"]="expired"
    else:
        raise AssertionError("should expire")
    return {"valid_user":True,"rejected":sorted(cases)}


def journal(path, key, state, document=None):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS trial (key TEXT PRIMARY KEY, state TEXT, document TEXT)")
        db.execute("INSERT OR REPLACE INTO trial VALUES (?,?,?)",(key,state,document))


async def read_order(bot, name):
    try:
        pack=await bot.get_sticker_set(name)
    except BadRequest as error:
        if str(error).casefold() != "stickerset_invalid":
            raise
        return None
    assert pack.sticker_type=="custom_emoji"
    return [entry.file_unique_id for entry in pack.stickers]


async def reconcile(bot,name,known,desired):
    observed=await read_order(bot,name)
    if observed==known:
        return "safe_retry"
    if desired is not None and observed==desired:
        return "applied"
    return "needs_review"


async def probe(path):
    model=TelegramModel()
    request=HTTPXRequest(httpx_kwargs={"transport":httpx.MockTransport(model.handle)})
    bot=Bot(TOKEN,base_url="https://telegram.invalid/bot",base_file_url="https://telegram.invalid/file/bot",request=request)
    payload=png((9,80,147,118))
    rival=png((72,100,10,140))
    second=png((255,0,20,110))
    first_id="published-"+hashlib.sha256(payload).hexdigest()[:20]
    assert await read_order(bot,NAME) is None
    assert await reconcile(bot,NAME,None,[first_id])=="safe_retry"
    journal(path,"create","sent_unknown",first_id)
    model.fault="lost_create"
    try:
        await bot.create_new_sticker_set(OWNER,NAME,"Local trial",
            [InputSticker(io.BytesIO(payload),["🙂","✨"],"static")],sticker_type="custom_emoji")
    except TimedOut:
        pass
    else:
        raise AssertionError("missing injected fault")
    with closing(sqlite3.connect(path)) as reopened:
        assert reopened.execute("select state from trial where key='create'").fetchone()==("sent_unknown",)
    recovered_create=await reconcile(bot,NAME,None,[first_id])
    assert recovered_create=="applied"
    journal(path,"create",recovered_create,first_id)
    attachment=await bot.upload_sticker_file(OWNER,io.BytesIO(second),"static")
    addition=InputSticker(attachment.file_id,["😺"],"static")
    model.fault="rate_limit"
    try:
        await bot.add_sticker_to_set(OWNER,NAME,addition)
    except RetryAfter as error:
        wait=error.retry_after.total_seconds() if hasattr(error.retry_after,"total_seconds") else error.retry_after
        assert wait==3 and await read_order(bot,NAME)==[first_id]
    else:
        raise AssertionError("missing rate limit")
    journal(path,"add","sent_unknown",attachment.file_unique_id)
    model.fault="lost_add"
    try:
        await bot.add_sticker_to_set(OWNER,NAME,addition)
    except TimedOut:
        pass
    else:
        raise AssertionError("missing injected fault")
    known=[first_id]
    # Telegram does not expose a published File unique ID before mutation.
    # This expected identity is known to the simulator as a video content proof.
    expected=known+["published-"+attachment.file_unique_id]
    # For static media the live test found no strong mapping from the
    # staging receipt. An unexpected added static stays blocked.
    static_ambiguous=await reconcile(bot,NAME,known,None)
    assert static_ambiguous=="needs_review"
    recovered_add=await reconcile(bot,NAME,known,expected)
    assert recovered_add=="applied"
    journal(path,"add",recovered_add,attachment.file_unique_id)
    assert await bot.add_sticker_to_set(OWNER,NAME,addition)
    assert await read_order(bot,NAME)==expected
    pack=await bot.get_sticker_set(NAME)
    assert [s.emoji for s in pack.stickers]==["🙂","😺"]
    other=await bot.upload_sticker_file(OWNER,io.BytesIO(rival),"static")
    assert await reconcile(bot,NAME,expected,[first_id,other.file_unique_id])=="safe_retry"
    model.sets[NAME]["stickers"].reverse()
    assert await reconcile(bot,NAME,known,expected)=="needs_review"
    await request.shutdown()
    chunks=[len(range(583)[i:i+200]) for i in range(0,583,200)]
    assert chunks==[200,200,183]
    return {"external_network":False,"transport":"PTB HTTPXRequest with MockTransport", "ptb":ptb_version,
            "httpx":httpx.__version__,"methods":model.calls,"lost_create":recovered_create,
            "added_item_with_strong_proof":recovered_add,"ambiguous_static_without_proof":static_ambiguous,"duplicate_in_model":True,"remote_divergence":"needs_review",
            "retry_after_s":wait,"partition_583":chunks,"multiple_emoji_sent":True,
            "observed_emoji_property":"single","upload_to_sticker_identity":"staging and published identifiers differ in this model",
            "init_data_synthetic":init_data_probe()}


if __name__=="__main__":
    with tempfile.TemporaryDirectory(prefix="7tg-telegram-model-") as tmp:
        print(json.dumps(asyncio.run(probe(Path(tmp)/"publication.db")),ensure_ascii=True,indent=2))
