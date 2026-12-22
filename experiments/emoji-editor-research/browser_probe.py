"""Serve bounded research fixtures to a disposable Chromium profile on loopback."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event, Thread
from urllib.parse import urlsplit

here=Path(__file__).resolve().parent
browser,assets,source,output=map(Path,sys.argv[1:])
served={
    "/":(here/"preview_probe.html","text/html; charset=utf-8"),
    "/ready.png":(assets/"ready.png","image/png"),
    "/ready.webm":(assets/"ready.webm","video/webm"),
    "/source.gif":(assets/"source.gif","image/gif"),
    "/sample.webp":(source/"shto-4x.webp","image/webp"),
    "/sample.avif":(source/"shto-4x.avif","image/avif")}
result={}
ready=Event()

class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def do_GET(self):
        item=served.get(urlsplit(self.path).path)
        if item is None:
            self.send_error(404)
            return
        path,mime=item
        body=path.read_bytes()
        assert len(body)<1_000_000
        self.send_response(200)
        self.send_header("Content-Type",mime)
        self.send_header("Content-Length",str(len(body)))
        self.send_header("X-Content-Type-Options","nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        size=int(self.headers.get("Content-Length",0))
        if self.path!="/result" or not 0<size<8192:
            self.send_error(400)
            return
        result.update(json.loads(self.rfile.read(size)))
        self.send_response(204)
        self.end_headers()
        ready.set()

with ThreadingHTTPServer(("127.0.0.1",0),Handler) as server, tempfile.TemporaryDirectory(
    dir=output.parent,prefix="headless-") as temporary:
    thread=Thread(target=server.serve_forever,daemon=True)
    thread.start()
    try:
        profile=Path(temporary)/"profile"
        address=f"http://127.0.0.1:{server.server_port}/"
        if "firefox" in browser.stem.lower():
            profile.mkdir()
            command=[str(browser),"--headless","--no-remote","--profile",str(profile),address]
        else:
            command=[str(browser),"--headless","--disable-gpu","--no-first-run","--no-default-browser-check",
                     "--disable-background-networking",f"--user-data-dir={profile}",address]
        with subprocess.Popen(command,stdout=subprocess.DEVNULL,
                 stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0)) as control:
            try:
                if not ready.wait(30):
                    raise RuntimeError("Chromium did not return the test result")
            finally:
                control.terminate()
                control.wait(timeout=6)
    finally:
        server.shutdown()
        thread.join()
    result["fixtures_sha256"]={name:hashlib.sha256(path.read_bytes()).hexdigest()
                               for name,(path,_) in served.items() if name!="/"}
output.write_text(json.dumps(result,ensure_ascii=True,indent=2)+"\n",encoding="utf8")
print(json.dumps(result,ensure_ascii=True,indent=2))
