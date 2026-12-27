"""Publish one synthetic mixed set to the previously confirmed test-bot owner."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic, sleep

from editor.auth import State, credential
from editor.publication import Publications
from editor.telegram_publish import ApiFailure, Telegram
from editor.validation import validate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--owner-record", type=Path, required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    token = credential(args.token_file)
    confirmed = json.loads(args.owner_record.read_text(encoding="utf-8-sig"))
    telegram = Telegram(token)
    service = None
    try:
        bot = telegram.profile()
        if (bot["id"] != int(confirmed["bot_id"]) or bot["username"].lower() == "seventelegram_bot"
                or telegram.call("getWebhookInfo").get("url")):
            raise ValueError("Expected the previously verified test bot without a webhook")
        owner = int(confirmed["owner_id"])
        state = State(args.state, token)
        samples = [("leaf.webp", ["👍", "✨"]), ("wave.webm", ["👋", "🙂"])]
        items, assets = [], []
        for name, labels in samples:
            data = (Path("editor/web/demo") / name).read_bytes()
            profile = validate(data)
            if not profile["ready"]:
                raise ValueError("Fixture is incompatible")
            assets.append(data)
            items.append({"sha256":sha256(data).hexdigest(),"format":profile["format"],
                          "size":len(data),"emojis":labels})
        plan = {"draft":"aa99d48b-b939-4d69-bca2-6e4b9780cfc0","revision":1,
                "name":args.name,"title":"7TG editor verification","items":items}
        def start():
            return Publications(state,token,bot["username"],telegram,worker=False)
        service = start()
        job = service.stage(owner,plan)
        if job["status"] == "staging":
            for pos, row in enumerate(items):
                receipt = service.receipts.issue(owner,row["sha256"],row["format"])
                service.put(owner,job["id"],pos,assets[pos],receipt)
            job = service.confirm(owner,job["id"])
        assert service.confirm(owner,job["id"])["id"] == job["id"]
        deadline = monotonic() + 105
        restarts = 0
        while job["status"] in {"queued","running"} and monotonic() < deadline:
            if service.tick():
                if restarts < 2:
                    service.close()
                    service = start()
                    restarts += 1
            else:
                sleep(1)
            job = service.status(owner,job["id"])
        if job["status"] != "done":
            print(json.dumps({"status":job["status"],"reason":job["reason"],"confirmed":job["sent"]}))
            return 1
        part, = job["parts"]
        slug = part["url"].rsplit("/",1)[-1]
        assert slug == args.name + "_by_" + bot["username"].lower()
        proof = telegram.read(slug)
        rows = proof["stickers"]
        actual = [bool(row.get("is_video")) for row in rows]
        assert actual == [False,True]
        assert [row.get("emoji") for row in rows] == ["👍","👋"]
        assert telegram.video_digest(rows[1]) == items[1]["sha256"]
        # Restart after the terminal transaction, before delivering its durable notice.
        service.close()
        service = start()
        assert service.deliver()
        with state.transaction(write=False) as db:
            notice = db.execute("SELECT state, attempts FROM publication_notices WHERE job=?", (job["id"],)).fetchone()
            assert tuple(notice) == ("sent", 1)
        assert not service.deliver()
        # Telegram resolves an occupied name even if the letter case differs.
        assert telegram.read(slug.swapcase()) is not None
        data = {"bot":"dedicated test bot","private_owner_previously_verified":True,"messages_sent":1,
                "notification_after_restart":True,"duplicate_delivery_prevented":True,
                "slug_matches_request":True,"occupied_case_insensitive_readback":True,
                "status":"done","types":["static","video"],"submitted_emoji_counts":[2,2],
                "primary_emoji_readback_order":True,"video_bytes_preserved":True,
                "worker_restarts":restarts,"same_confirmation":True,"created_sets":1}
        args.output.write_text(json.dumps(data,indent=2) + "\n",encoding="utf-8")
        print(json.dumps(data))
        return 0
    except ApiFailure as error:
        print("Bot API preflight or verification:",error.kind)
        return 1
    finally:
        if service is not None:
            service.close()
        telegram.close()


if __name__ == "__main__":
    raise SystemExit(main())
