"""Isolated HTTPS fixture for Chromium; the HTTP handler and journal are real."""
import argparse
import subprocess
from threading import Thread
import json
from pathlib import Path
import ssl
import sys
from time import time

import httpx

from config import conversion_settings
from editor.auth import Authorization, State
from editor.catalog import EditorSevenTV
from editor.server import EditorServer

sys.path.insert(0, str(Path("tests").resolve()))
from test_editor_publication import FakeTelegram, SET_ID, TOKEN, signed  # test fixtures only


def mock_catalog():
    def respond(_request):
        item = {"alias":"Fixture 7TV", "emote":{"id":"01F6PWXW5R0005589X3BDJC4QC",
                "flags":{"animated":False,"private":False},"deleted":False,
                "images":[{"url":"https://cdn.7tv.app/emote/01F6PWXW5R0005589X3BDJC4QC/1x.webp",
                           "mime":"image/webp","width":32,"height":32,"frameCount":1,"size":140}]}}
        value = {"data":{"emoteSets":{"emoteSet":{"id":SET_ID,"name":"Коллекция 7TV",
                 "updatedAt":"2026-12-20T00:00:00Z","emotes":{"totalCount":1,"items":[item]}}}}}
        return httpx.Response(200, stream=httpx.ByteStream(json.dumps(value).encode()))
    return EditorSevenTV(transport=httpx.MockTransport(respond))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory",type=Path)
    parser.add_argument("--port",type=int,default=8844)
    parser.add_argument("--approve")
    parser.add_argument("--check", nargs=2, metavar=("CHROME", "PLAYWRIGHT"))
    args = parser.parse_args()
    base = args.directory
    state = State(base/"browser-state", TOKEN)
    authorization = Authorization(state,TOKEN)
    if args.approve:
        assert not authorization.approve(101,args.approve)
        assert authorization.approve(102,args.approve)
        return
    origin = f"https://localhost:{args.port}"
    launches = {"mini":authorization.launch(101,SET_ID), "browser":authorization.launch(102,None),
                "init":signed(101,int(time()),query_id="fixture-webview"),
                "local":authorization.launch(101,None),
                "localInit":signed(101,int(time()),query_id="fixture-local")}
    (base/"browser-launches.json").write_text(json.dumps(launches),encoding="utf-8")
    tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    tls.load_cert_chain(base/"browser-cert.pem",base/"browser-key.pem")
    with EditorServer(args.port,conversion_settings(Path.cwd()),None,origin=origin,
                      state=state,token=TOKEN,telegram=FakeTelegram(),catalog_factory=mock_catalog) as server:
        server.socket = tls.wrap_socket(server.socket,server_side=True)
        if args.check:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                subprocess.run([sys.executable, "-B", "experiments/emoji-editor/browser_fixtures.py", base], check=True)
                subprocess.run(["node", "experiments/emoji-editor/publication_browser_check.cjs",
                                origin, base, *args.check, sys.executable], check=True, timeout=110)
                assert len(server.telegram.messages) == 2
                owner, text = server.telegram.messages[0]
                assert owner == 102 and "@Stickers" in text and "Forest_7_by_fixture_bot" in text
                owner, text = server.telegram.messages[1]
                assert owner == 101 and "@Stickers" in text and "Mini_7_by_fixture_bot" in text
                assert len(server.telegram.sets) == 2 and len(server.telegram.writes) == 5
                assert all(labels == ["😀"] for _,labels,_ in server.telegram.received)
            finally:
                server.shutdown()
                worker.join()
            return
        print(origin,flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
