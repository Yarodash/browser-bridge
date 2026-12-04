"""Local test site for the browser bridge: runs tools/claude-bridge.user.js in a normal browser through a small
GM_* shim (gm-shim.js), without Tampermonkey and without any job site.

  python -I tools/bridge_test/serve_test.py [--port 8767] [--bridge 8770]

Pages: http://127.0.0.1:8767/app/start (React-controlled inputs, contenteditable, file input, Send button,
pushState, dialog, new messages, a cross-origin iframe from localhost:8767) and the same on http://localhost:8767/
(another origin, for cross-domain navigation). /bridge/* is proxied to the bridge on 127.0.0.1:<bridge>, so the
shim needs no CORS; /gm/tab keeps the GM_getTab object for the one test tab.
"""
import http.client
import json
import pathlib
import select
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = pathlib.Path(__file__).resolve().parent
SCRIPT = HERE.parent / "claude-bridge.user.js"
args = sys.argv[1:]
PORT = int(args[args.index("--port") + 1]) if "--port" in args else 8767
BRIDGE = int(args[args.index("--bridge") + 1]) if "--bridge" in args else 8770
tab_store = {"obj": {}}


def closed(sock):
    try:
        r, _, _ = select.select([sock], [], [], 0)
        return bool(r) and sock.recv(1, socket.MSG_PEEK) == b""
    except OSError:
        return True


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def route(self, method):
        path = self.path.split("?")[0]
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)) if method == "POST" else None
        if path.startswith("/bridge/"):
            return self.proxy(method, self.path[len("/bridge"):], body)
        if path == "/gm/tab":
            if method == "POST":
                tab_store["obj"] = json.loads(body or b"{}")
            return self.send(200, json.dumps(tab_store["obj"]).encode(), "application/json")
        if path == "/claude-bridge.user.js":
            return self.send(200, SCRIPT.read_bytes(), "text/javascript; charset=utf-8")
        if path in ("/gm-shim.js", "/frame.html"):
            f = HERE / path[1:]
            return self.send(200, f.read_bytes(), "text/javascript" if path.endswith(".js") else "text/html; charset=utf-8")
        if path == "/" or path.startswith("/app/"):
            return self.send(200, (HERE / "index.html").read_bytes(), "text/html; charset=utf-8")
        self.send(404, b"not found", "text/plain")

    def proxy(self, method, path, body):
        """Forward to the bridge; if the browser drops the request (page unload), drop the upstream one too,
        like Chrome does for a real GM_xmlhttpRequest abort."""
        conn = http.client.HTTPConnection("127.0.0.1", BRIDGE, timeout=40)
        out = {}

        def up():
            try:
                hdr = {k: v for k, v in self.headers.items() if k.lower() in ("x-claude-bridge", "content-type")}
                hdr["Host"] = f"127.0.0.1:{BRIDGE}"
                conn.request(method, path, body=body, headers=hdr)
                r = conn.getresponse()
                out["r"] = (r.status, r.read(), r.getheader("Content-Type") or "application/octet-stream")
            except Exception as e:  # noqa: BLE001
                out["e"] = e

        t = threading.Thread(target=up, daemon=True)
        t.start()
        while t.is_alive():
            t.join(0.2)
            if t.is_alive() and closed(self.connection):
                try:
                    conn.sock and conn.sock.close()
                except OSError:
                    pass
                return
        if "r" in out:
            try:
                self.send(*out["r"])
            except OSError:
                pass
        else:
            self.send(502, json.dumps({"error": str(out.get("e"))}).encode(), "application/json")


if __name__ == "__main__":
    print(f"bridge test site on http://127.0.0.1:{PORT}/app/start (bridge 127.0.0.1:{BRIDGE})", flush=True)
    ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
