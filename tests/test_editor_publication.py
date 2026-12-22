import hashlib
import hmac
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock
from urllib.parse import parse_qsl, urlencode
from uuid import uuid4

import httpx

from config import conversion_settings
from bot.handlers import SCHEDULER_KEY, editor_zip, handle_message, start_command
from editor.auth import Authorization, EditorError, State, init_data
from editor.publication import Publications, STAGING_AGE
from editor.server import EditorServer
from editor.telegram_publish import ApiFailure, Telegram

TOKEN = "123456:test_fixture_only"
ORIGIN = "https://editor.fixture"
SET_ID = "01M5SXSSG9QE3YT2P21T4HVJGH"
ROOT = Path(__file__).resolve().parents[1]


def signed(owner=101, stamp=1000, **extra):
    fields = {"auth_date": str(stamp), "user": json.dumps({"id": owner, "first_name": "Fixture"}, ensure_ascii=False),
              "signature": "example-third-party-signature", **extra}
    canonical = "\n".join(name + "=" + fields[name] for name in sorted(fields))
    key = hmac.digest(b"WebAppData", TOKEN.encode(), "sha256")
    return urlencode({**fields, "hash": hmac.new(key, canonical.encode(), "sha256").hexdigest()})


def prepared(count, video=()):
    data = [f"fixture-{i}".encode() for i in range(count)]
    items = [{"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw),
              "format": "webm" if i in video else "webp", "emojis": ["👍", "✨"]} for i, raw in enumerate(data)]
    return {"draft": str(uuid4()), "revision": 5, "title": "Fixture pack", "items": items}, data


class Clock:
    now = 1000

    def __call__(self):
        return self.now


class FakeTelegram:
    def __init__(self, *, rewrite=True):
        self.sets, self.uploads, self.writes, self.received = {}, {}, [], []
        self.fail = {}
        self.rewrite = rewrite

    def profile(self):
        return {"id":123456, "is_bot":True, "username":"fixture_bot"}

    def close(self):
        pass

    def upload(self, owner, fmt, data):
        file_id = str(len(self.uploads))
        self.uploads[file_id] = {"data": data, "fmt": fmt, "owner": owner}
        return file_id, "upload-" + file_id

    def write(self, owner, part, item):
        file_id = item["file_id"]
        self.writes.append((owner, part["slug"], file_id))
        action, error = self.fail.pop(len(self.writes), (True, None))
        if action:
            target = self.sets.setdefault(part["slug"], {"title":part["title"], "sticker_type":"custom_emoji", "stickers":[]})
            if not any(row["file_id"] == file_id for row in target["stickers"]):
                self.received.append((owner, item["labels"], self.uploads[file_id]["data"]))
                target["stickers"].append({"custom_emoji_id": "custom-" + file_id, "file_id": file_id,
                                           "file_unique_id": ("published-" if self.rewrite else "upload-") + file_id,
                                           "emoji": item["labels"][0], "is_video": item["format"] == "webm"})
        if error:
            raise error

    def read(self, slug):
        return self.sets.get(slug)

    def video_digest(self, sticker):
        return hashlib.sha256(self.uploads[sticker["file_id"]]["data"]).hexdigest()


class AuthTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.clock = Clock()
        self.state = State(self.directory.name, TOKEN)
        self.auth = Authorization(self.state, TOKEN, clock=self.clock)

    def test_signed_fresh_distinct_and_bound_to_bot(self):
        owner, _, _ = init_data(signed(), TOKEN, 1000)
        self.assertEqual(owner, 101)
        invalid = [signed(stamp=699), signed(stamp=1031), signed(chat_type="group"),
                   signed() + "&user=duplicate", signed(owner=0), signed().replace("1000", "1001")]
        for data in invalid:
            with self.subTest(data=data), self.assertRaisesRegex(EditorError, "auth_invalid"):
                init_data(data, TOKEN, 1000)
        with self.assertRaisesRegex(EditorError, "auth_invalid"):
            init_data(signed(), "654321:unrelated", 1000)

    def test_mini_launch_owner_replay_session_and_cross_account(self):
        ticket = self.auth.launch(101, SET_ID)
        with self.assertRaisesRegex(EditorError, "auth_invalid"):
            self.auth.mini(signed(102), ticket)
        state = self.auth.mini(signed(), ticket)
        bearer = "Bearer " + state["session"]
        self.assertEqual(self.auth.check(bearer).source, SET_ID)
        self.assertEqual(self.auth.resume(bearer, signed())["workspace"], state["workspace"])
        with self.assertRaisesRegex(EditorError, "auth_invalid"):
            self.auth.resume(bearer, signed(102))
        with self.assertRaisesRegex(EditorError, "auth_replayed"):
            Authorization(self.state, TOKEN, clock=self.clock).mini(urlencode(list(reversed(parse_qsl(signed())))))
        self.clock.now += 7201
        with self.assertRaisesRegex(EditorError, "auth_required"):
            self.auth.check(bearer)

    def test_browser_forwarded_link_requires_owner_and_proof(self):
        ticket = self.auth.launch(101, SET_ID)
        view = self.auth.browser(ticket)
        key, proof = view["challenge"], view["proof"]
        self.assertEqual(self.auth.exchange(key, proof), {"pending":True})
        self.assertFalse(self.auth.approve(102, key))
        self.assertTrue(self.auth.approve(101, key))
        with self.assertRaisesRegex(EditorError, "link_expired"):
            self.auth.exchange(key, "x" * 32)
        result = self.auth.exchange(key, proof)
        self.assertEqual(self.auth.check("Bearer " + result["session"]).owner, 101)
        with self.assertRaisesRegex(EditorError, "link_expired"):
            self.auth.exchange(key, proof)
        with self.assertRaisesRegex(EditorError, "link_expired"):
            self.auth.browser(ticket)


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.directory = TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.clock = Clock()
        self.state = State(self.directory.name, TOKEN)
        self.bot = FakeTelegram()
        self.open()
        self.addCleanup(lambda: self.service.close())

    def open(self):
        self.service = Publications(self.state, TOKEN, "fixture_bot", self.bot, clock=self.clock, worker=False)

    def restart(self):
        self.service.close()
        self.open()

    def upload_plan(self, count, *, owner=101, video=()):
        plan, raw = prepared(count, video)
        job = self.service.stage(owner, plan)
        for index, item in enumerate(plan["items"]):
            receipt = self.service.receipts.issue(owner, item["sha256"], item["format"])
            self.service.put(owner, job["id"], index, raw[index], receipt)
        return job["id"], plan, raw

    def finish(self, job, owner=101):
        for _ in range(4000):
            reply = self.service.status(owner, job)
            if reply["status"] not in {"queued","running"}:
                return reply
            if not self.service.tick():
                self.clock.now += 20
        self.fail("Job did not reach a terminal state")

    def test_200_201_order_labels_and_repeat_confirmation(self):
        for size in (200,201):
            with self.subTest(size=size):
                start = len(self.bot.received)
                job, plan, raw = self.upload_plan(size)
                self.assertEqual(self.service.stage(101,plan)["id"],job)
                self.service.confirm(101,job,True)
                self.assertEqual(self.service.confirm(101,job,True)["id"],job)
                done = self.finish(job)
                self.assertEqual(done["status"],"done")
                self.assertEqual([p["count"] for p in done["parts"]], [200] if size == 200 else [200,1])
                self.assertEqual([row[2] for row in self.bot.received[start:]],raw)
                self.assertTrue(all(row[1] == ["👍","✨"] for row in self.bot.received[start:]))
                self.assertEqual(self.service.confirm(101,job,True)["status"],"done")
                self.assertEqual(len(self.bot.received) - start,size)
                self.assertEqual(self.service.status(101,job)["staged"],0)

    def test_restart_before_write_and_after_ack(self):
        job, _, _ = self.upload_plan(2)
        self.service.confirm(101,job,True)
        self.service.tick()
        self.restart()
        self.service.tick()
        self.assertEqual(len(self.bot.writes),1)
        self.restart()
        self.assertEqual(self.finish(job)["sent"],2)
        self.assertEqual(len(self.bot.writes),2)

    def test_committed_lost_webm_reconciles_after_restart(self):
        job, _, _ = self.upload_plan(2,video=(0,))
        self.bot.fail[1] = (True,ApiFailure("ambiguous"))
        self.service.confirm(101,job,True)
        self.service.tick()
        self.service.tick()
        self.restart()
        self.assertEqual(self.finish(job)["status"],"done")
        self.assertEqual(len(self.bot.writes),2)

    def test_ambiguous_static_and_partial_success_preserve_verified_prefix(self):
        job, _, _ = self.upload_plan(3)
        self.bot.fail[2] = (True,ApiFailure("ambiguous"))
        self.service.confirm(101,job,True)
        result = self.finish(job)
        self.assertEqual((result["status"],result["sent"]),("review",1))
        self.assertEqual(result["parts"][0]["count"],1)
        self.restart()
        self.assertFalse(self.service.tick())
        self.assertEqual(len(self.bot.writes),2)

    def test_retry_after_survives_restart_and_does_not_change_operation(self):
        job, _, _ = self.upload_plan(1)
        self.bot.fail[1] = (False,ApiFailure("retry",41))
        self.service.confirm(101,job,True)
        self.service.tick()
        self.service.tick()
        self.restart()
        self.clock.now += 40
        self.assertFalse(self.service.tick())
        self.clock.now += 1
        self.assertEqual(self.finish(job)["status"],"done")
        self.assertEqual(self.bot.writes[0], self.bot.writes[1])

    def test_bounded_retry_only_after_unchanged_prefix(self):
        job, _, _ = self.upload_plan(1)
        self.bot.fail[1] = (False,ApiFailure("ambiguous"))
        self.service.confirm(101,job,True)
        self.assertEqual(self.finish(job)["sent"],1)
        self.assertEqual(self.bot.writes[0],self.bot.writes[1])

    def test_cancel_before_write_and_after_observed_prefix(self):
        job, _, _ = self.upload_plan(3)
        self.service.confirm(101,job,True)
        while self.service.status(101,job)["sent"] < 1:
            self.service.tick()
        self.service.cancel(101,job)
        self.restart()
        result = self.finish(job)
        self.assertEqual((result["status"],result["sent"]),("cancelled",1))
        self.assertEqual(len(self.bot.writes),1)

    def test_external_order_change_stops_submission(self):
        job, _, _ = self.upload_plan(3)
        self.service.confirm(101,job,True)
        while self.service.status(101,job)["sent"] < 1:
            self.service.tick()
        next(iter(self.bot.sets.values()))["stickers"][0]["custom_emoji_id"] = "external"
        result = self.finish(job)
        self.assertEqual((result["status"],result["reason"]),("review","publication_changed"))
        self.assertEqual(len(self.bot.writes),1)

    def test_permissions_consent_integrity_and_pruning(self):
        plan, raw = prepared(1)
        job = self.service.stage(101,plan)["id"]
        receipt = self.service.receipts.issue(101,plan["items"][0]["sha256"],"webp")
        self.assertEqual(self.service.list(102),{"jobs":[]})
        for operation in (lambda: self.service.status(102,job),lambda: self.service.cancel(102,job),
                          lambda: self.service.confirm(102,job,True),lambda: self.service.put(102,job,0,raw[0],receipt)):
            with self.assertRaisesRegex(EditorError,"not_found"):
                operation()
        with self.assertRaisesRegex(EditorError,"publication_consent"):
            self.service.confirm(101,job,False)
        with self.assertRaisesRegex(EditorError,"publication_incomplete"):
            self.service.confirm(101,job,True)
        with self.assertRaisesRegex(EditorError,"publication_integrity"):
            self.service.put(101,job,0,raw[0]+b"x",receipt)
        with self.assertRaisesRegex(EditorError,"publication_media"):
            self.service.put(101,job,0,raw[0],self.service.receipts.issue(102,plan["items"][0]["sha256"],"webp"))
        self.clock.now += STAGING_AGE+1
        self.service.tick()
        with self.assertRaisesRegex(EditorError,"not_found"):
            self.service.status(101,job)


class EditorBotTests(unittest.IsolatedAsyncioTestCase):
    async def test_edit_launch_preserves_explicit_and_default_zip_paths(self):
        with TemporaryDirectory() as directory:
            auth = Authorization(State(directory,TOKEN),TOKEN)
            owner = SimpleNamespace(id=101)
            chat = SimpleNamespace(id=101,type="private")
            original = "https://7tv.app/emote-sets/" + SET_ID
            message = SimpleNamespace(text=original,reply_text=AsyncMock())
            update = SimpleNamespace(effective_user=owner,effective_chat=chat,effective_message=message)
            scheduler = SimpleNamespace(submit=Mock())
            config = {SCHEDULER_KEY:scheduler, "editor":(ORIGIN,auth)}
            context = SimpleNamespace(application=SimpleNamespace(bot_data=config),args=[])
            await handle_message(update,context)
            scheduler.submit.assert_not_called()
            keys = message.reply_text.call_args.kwargs["reply_markup"].inline_keyboard
            self.assertIn("#launch=",keys[1][0].web_app.url)
            pair = auth.browser(keys[2][0].url.split("#enter=")[1])
            context.args = ["edit_" + pair["challenge"]]
            await start_command(update,context)
            session = auth.exchange(pair["challenge"],pair["proof"])
            self.assertEqual(session["source"],SET_ID)
            update.callback_query = SimpleNamespace(message=message,from_user=owner,
                                                   data=keys[0][0].callback_data,answer=AsyncMock())
            await editor_zip(update,context)
            self.assertEqual(scheduler.submit.call_args.args[2].id,SET_ID)
            config.pop("editor")
            await handle_message(update,context)
            self.assertEqual(scheduler.submit.call_count,2)


class ServerIsolationTests(unittest.TestCase):
    def test_http_origin_and_foreign_preparation_and_publication(self):
        with TemporaryDirectory() as directory:
            server = EditorServer(0,conversion_settings(ROOT),None,origin=ORIGIN,
                                  state=State(directory,TOKEN),token=TOKEN,telegram=FakeTelegram())
            thread = Thread(target=server.serve_forever,daemon=True)
            thread.start()
            try:
                with httpx.Client(base_url=f"http://127.0.0.1:{server.server_port}",
                                  headers={"Host":"editor.fixture","Origin":ORIGIN,"X-7TG-Editor":"1"},
                                  trust_env=False) as client:
                    def send(uri,payload,token=None,**headers):
                        return client.post("/api/"+uri,json=payload,
                                           headers={**({"Authorization":"Bearer "+token} if token else {}),**headers})
                    self.assertEqual(send("auth/mini",{},Origin="https://elsewhere.fixture").status_code,403)
                    stamp = int(server.auth.clock())
                    a = send("auth/mini",{"data":signed(101,stamp)}).json()["session"]
                    b = send("auth/mini",{"data":signed(102,stamp)}).json()["session"]
                    self.assertEqual(send("prepare/start",{},None).status_code,401)
                    work = send("prepare/start",{"items":[{"kind":"local"}]},a).json()["token"]
                    self.assertEqual(send(f"prepare/{work}/status",{},b).json()["error"],"expired")
                    self.assertEqual(send(f"prepare/{work}/status",{},a).status_code,200)
                    with server.item_slot:
                        busy = client.post(f"/api/prepare/{work}/item/0", content=b"x" * 200_000,
                                           headers={"Authorization":"Bearer "+a,"Content-Type":"application/octet-stream"})
                        self.assertEqual((busy.status_code,busy.json()["error"]),(429,"busy"))
                    draft,_ = prepared(1)
                    job = send("publication/stage",draft,a).json()["id"]
                    self.assertEqual(send(f"publication/{job}/status",{},b).status_code,404)
                    self.assertEqual(send(f"publication/{job}/confirm",{"consent":True},b).status_code,404)
            finally:
                server.shutdown()
                thread.join()
                server.server_close()


class BotApiTests(unittest.TestCase):
    def test_real_http_contract_body_and_retry_after(self):
        calls = []
        def exchange(request):
            method = request.url.path.split("/")[-1]
            calls.append(method)
            if method == "uploadStickerFile":
                self.assertIn(b'name="sticker_format"',request.content)
                self.assertIn(b"\r\nvideo\r\n",request.content)
                return httpx.Response(200,json={"ok":True,"result":{"file_id":"1","file_unique_id":"2"}})
            data = json.loads(request.content)
            self.assertEqual(data["stickers"],[{"sticker":"1","emoji_list":["❤️","🙂"],"format":"video"}])
            self.assertEqual(data["sticker_type"],"custom_emoji")
            return httpx.Response(429,json={"ok":False,"parameters":{"retry_after":73}})
        api = Telegram(TOKEN,transport=httpx.MockTransport(exchange))
        self.addCleanup(api.close)
        self.assertEqual(api.upload(1,"webm",b"fixture"),("1","2"))
        with self.assertRaises(ApiFailure) as error:
            api.write(1,{"count":0,"slug":"fixture","title":"Fixture"},
                      {"file_id":"1","labels":["❤️","🙂"],"format":"webm"})
        self.assertEqual((error.exception.kind,error.exception.seconds),("retry",73))
        self.assertEqual(calls,["uploadStickerFile","createNewStickerSet"])
