"""Black-box testing of the separate Oracle editor. Live mode recognizes exactly one test draft."""
import argparse
from base64 import b64decode
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import hmac
from io import BytesIO
import json
from pathlib import Path
from secrets import token_hex
from time import monotonic, sleep, time
from urllib.parse import urlencode

import httpx
from PIL import Image, ImageDraw

from editor.auth import credential, https_origin
from editor.telegram_publish import Telegram

SET = "01M5SXSSG9QE3YT2P21T4HVJGH"
LIVE_DRAFT = "b37ae711-4101-40f4-9bd0-e5493118f5c8"


def init_data(owner, token):
    fields = {"auth_date":str(int(time())), "query_id":token_hex(12),
              "user":json.dumps({"id":owner,"first_name":"7TG acceptance"},separators=(",",":"))}
    content = "\n".join(f"{key}={fields[key]}" for key in sorted(fields))
    key = hmac.digest(b"WebAppData",token.encode("ascii"),"sha256")
    return urlencode({**fields,"hash":hmac.new(key,content.encode(),"sha256").hexdigest()})


def request(client, route, data=None, *, auth=None, raw=None, receipt=None, expected=200):
    headers = {}
    if auth:
        headers["Authorization"] = "Bearer " + auth
    if receipt:
        headers["X-7TG-Prepared"] = receipt
    if raw is None:
        params = {"json":data or {}}
    else:
        headers["Content-Type"] = "application/octet-stream"
        params = {"content":raw}
    answer = client.post("/api/" + route, headers=headers, **params)
    try:
        result = answer.json()
    except ValueError:
        result = {}
    if answer.status_code != expected:
        raise RuntimeError(f"{route.split('/')[0]}: HTTP {answer.status_code}, {result.get('error','unknown')}")
    return result


def raster(index, side=100):
    color = ((31 + index * 23) % 256, (101 + index * 37) % 256, (193 + index * 13) % 256)
    image = Image.new("RGBA",(side,side),(*color,255))
    draw = ImageDraw.Draw(image)
    draw.ellipse((7,7,side-7,side-7),fill=(245,236,220,255))
    for bit in range(8):
        value = (35,55,90,255) if index & (1 << bit) else (*color,255)
        x,y = 21 + 15*(bit%4),34 + 16*(bit//4)
        draw.rectangle((x,y,x+11,y+11),fill=value)
    draw.rectangle((22,69,77,76),fill=(20,40,80,255))
    with BytesIO() as buffer:
        image.save(buffer,"PNG",optimize=True)
        return buffer.getvalue()


def gif():
    frames = [Image.new("RGBA",(120,120),color) for color in ((225,55,27,240),(5,88,214,255),(25,190,40,255))]
    with BytesIO() as buffer:
        frames[0].save(buffer,"GIF",save_all=True,append_images=frames[1:],duration=100,loop=0)
        return buffer.getvalue()


def remote_descriptor(snapshot, row):
    return {"kind":"7tv","setId":snapshot["setId"],"key":row["key"],
            "version":snapshot["version"],"fingerprint":snapshot["fingerprint"]}


def smoke(client, owner, token, auth):
    assert client.get("/readyz").json()=={"ready":True}
    assert request(client,"publication/list",expected=401)["error"]=="auth_required"
    wrong = request(client,"auth/mini",{"data":init_data(owner+1,token)},expected=401)
    assert wrong["error"]=="auth_invalid"
    snapshot=request(client,"set",{"link":"https://7tv.app/emote-sets/"+SET},auth=auth)
    selected=[next(item for item in snapshot["items"] if item["name"]==name and not item["error"])
              for name in ("SHTO","xdd")]
    test_plan=[remote_descriptor(snapshot,row) for row in selected]
    source_plan=request(client,"prepare/start",{"items":test_plan},auth=auth)
    local_plan=request(client,"prepare/start",{"items":[{"kind":"local"}]*2},auth=auth)
    temporary=[request(client,"prepare/start",{"items":[{"kind":"local"}]},auth=auth)["token"]
               for _ in range(4)]
    assert request(client,"prepare/start",{"items":[{"kind":"local"}]},auth=auth,expected=429)["error"]=="busy"
    for identifier in temporary:
        request(client,"prepare/"+identifier+"/finish",auth=auth)
    source_prefix="prepare/"+source_plan["token"]+"/"
    local_prefix="prepare/"+local_plan["token"]+"/"
    outcomes={}
    local_animated=gif()
    def submit(prefix,pos,raw):
        begin=monotonic()
        for attempt in range(20):
            try:
                response=request(client,prefix+"item/"+str(pos),auth=auth,raw=raw)
            except RuntimeError as error:
                if str(error).endswith("HTTP 429, busy"):
                    outcomes["contended"]=True
                    sleep(.25)
                    continue
                raise
            assert response["ready"], response.get("reason")
            assert sha256(b64decode(response["bytes"])).hexdigest()==response["sha256"]
            return response,monotonic()-begin
        raise RuntimeError("Timed out waiting for the shared preparation worker")
    with ThreadPoolExecutor(max_workers=2) as executor:
        first=executor.submit(submit,source_prefix,0,None)
        second=executor.submit(submit,local_prefix,0,local_animated)
        remote_motion,remote_seconds=first.result()
        local_motion,local_seconds=second.result()
    remote_static,_=submit(source_prefix,1,None)
    original=raster(5)
    local_ready,_=submit(local_prefix,1,original)
    assert local_ready["unchanged"] and b64decode(local_ready["bytes"])==original
    assert [remote_motion["format"],remote_static["format"],local_motion["format"]]==["webm","webp","webm"]
    for prefix in (source_prefix,local_prefix):
        request(client,prefix+"finish",auth=auth)
    return {"remote_metadata":snapshot["total"],"remote_selected":2,"remote_excluded":snapshot["total"]-2,
            "remote_formats":[remote_motion["format"],remote_static["format"]],"local_formats":["webm","png"],
            "compatible_bytes_preserved":True,"parallel_bounded":outcomes.get("contended",False),
            "prepared_session_quota":True,"anonymous_denied":True,"unlisted_owner_denied":True,
            "remote_animation_seconds":round(remote_seconds,3),"local_animation_seconds":round(local_seconds,3)}


def live(client, auth, output, name):
    prior=request(client,"publication/list",auth=auth)["jobs"]
    existing=next((row for row in prior if row["draft"]==LIVE_DRAFT),None)
    if existing is not None:
        return existing["id"]
    items,media=[],[]
    source=[raster(index) for index in range(200)]
    assert len(set(map(lambda raw:sha256(raw).hexdigest(),source)))==200
    plan=request(client,"prepare/start",{"items":[{"kind":"local"}]*200},auth=auth)
    prefix="prepare/"+plan["token"]+"/"
    clock=monotonic()
    try:
        for index,raw in enumerate(source):
            reply=request(client,prefix+"item/"+str(index),auth=auth,raw=raw)
            assert reply["ready"] and reply["unchanged"] and b64decode(reply["bytes"])==raw
            items.append({"sha256":reply["sha256"],"format":"png","size":len(raw),
                          "emojis":[["🙂","👍","⭐","🎈"][index%4],"✨"]})
            media.append(reply["receipt"])
    finally:
        request(client,prefix+"finish",auth=auth)
    proposal={"draft":LIVE_DRAFT,"name":name,"revision":1,"title":"7TG Oracle test 200","items":items}
    stage=request(client,"publication/stage",proposal,auth=auth)
    identifier=stage["id"]
    base="publication/"+identifier+"/"
    for number,raw in enumerate(source):
        request(client,base+"file/"+str(number),auth=auth,raw=raw,receipt=media[number])
    request(client,base+"confirm",{},auth=auth)
    output.write_text(json.dumps({"id":identifier,"confirmed_epoch":time(),
                                  "prepare_stage_seconds":round(monotonic()-clock,3),
                                  "fixtures":len(source),"unique_hashes":len(items)}),encoding="utf-8")
    print("200 unique PNG staged; one publication confirmed",flush=True)
    return identifier


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin")
    parser.add_argument("token",type=Path)
    parser.add_argument("owner",type=Path)
    parser.add_argument("output",type=Path)
    parser.add_argument("action",choices=["smoke","live","poll","verify"])
    parser.add_argument("--name")
    args=parser.parse_args()
    if args.action=="live" and not args.name:
        parser.error("--name is required for live")
    origin=https_origin(args.origin)
    assert origin.endswith(".trycloudflare.com")
    owner_record=json.loads(args.owner.read_bytes())
    owner=int(owner_record["owner_id"])
    token=credential(args.token)
    assert str(owner_record["bot_id"])==token.split(":")[0]
    with httpx.Client(base_url=origin,headers={"Origin":origin,"X-7TG-Editor":"1"},
                      timeout=httpx.Timeout(75,connect=12),trust_env=False) as client:
        auth=request(client,"auth/mini",{"data":init_data(owner,token)})["session"]
        if args.action=="smoke":
            outcome=smoke(client,owner,token,auth)
        elif args.action=="live":
            return live(client,auth,args.output,args.name)
        else:
            previous=json.loads(args.output.read_bytes())
            status=request(client,"publication/"+previous["id"]+"/status",auth=auth)
            result={key:status[key] for key in ("status","sent","total","waiting","reason")}
            result["elapsed_seconds"]=round(time()-previous["confirmed_epoch"],2)
            result["parts"]=[row["count"] for row in status["parts"]]
            if args.action=="verify":
                if status["status"] != "done" or result["parts"] != [200]:
                    raise RuntimeError("The authorized live publication is not complete")
                telegram=Telegram(token)
                try:
                    part=telegram.read(status["parts"][0]["url"].rsplit("/",1)[-1])
                    stickers=part["stickers"]
                    identifiers={row["custom_emoji_id"] for row in stickers}
                    assert len(stickers)==len(identifiers)==200
                    assert all(row["emoji"]==["🙂","👍","⭐","🎈"][i%4] for i,row in enumerate(stickers))
                finally:
                    telegram.close()
                result["unique_custom_ids"]=len(identifiers)
                result["primary_emoji_order_verified"]=True
            print(json.dumps(result),flush=True)
            return
        args.output.write_text(json.dumps(outcome,indent=2)+"\n",encoding="utf-8")
        print(json.dumps(outcome))


if __name__ == "__main__":
    main()
