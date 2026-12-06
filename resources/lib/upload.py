"""Receiving a file from a phone or computer's browser: a web page on the home network, for as
long as Kodi waits for it, where an export can be chosen and sent to this device.

``Receiver`` serves one page at http://<this device>:<port>/<code>; the code (random, in the
address shown on the TV) keeps other devices on the network from sending files or seeing the
page. The page sends the chosen file as the body of a POST to the same address, its name in the
X-File-Name header (URL-encoded). The first file received is kept (``received``); the server is
stopped by the caller. No Kodi imports, so it runs (and is tested) outside Kodi.
"""

import html
import http.server
import json
import secrets
import threading
import urllib.parse

PORT = 52403
CODE_LETTERS = "abcdefghjkmnpqrstuvwxyz23456789"  # none that read alike (l, 1, o, 0, i)
CODE_LENGTH = 6
MAX_BYTES = 64 * 1024 * 1024
CHUNK = 64 * 1024

PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Send to Tally</title>
<style>
:root { --bg: #f6f6f4; --card: #fff; --text: #1c1c1e; --muted: #6b6b70; --accent: #2f6fde;
        --line: #dcdcde; --ok: #1f8a4c; --bad: #c0392b; }
@media (prefers-color-scheme: dark) {
  :root { --bg: #151517; --card: #202024; --text: #f2f2f4; --muted: #a0a0a8; --accent: #6b9bff;
          --line: #34343a; --ok: #4cc77f; --bad: #ff6b5e; }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text);
       font: 16px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif; }
main { max-width: 30rem; margin: 0 auto; padding: 2rem 1rem; }
h1 { font-size: 1.5rem; margin: 0 0 .25rem; }
p { color: var(--muted); margin: 0 0 1.5rem; }
.card { background: var(--card); border: 1px solid var(--line); border-radius: 14px; padding: 1.25rem; }
label.pick { display: block; border: 2px dashed var(--line); border-radius: 10px; padding: 1.5rem 1rem;
             text-align: center; cursor: pointer; }
label.pick:hover { border-color: var(--accent); }
#name { display: block; margin-top: .5rem; font-weight: 600; word-break: break-all; }
input[type=file] { position: absolute; width: 1px; height: 1px; opacity: 0; }
button { width: 100%; margin-top: 1rem; padding: .85rem; font: inherit; font-weight: 600; border: 0;
         border-radius: 10px; background: var(--accent); color: #fff; cursor: pointer; }
button:disabled { opacity: .45; cursor: default; }
progress { width: 100%; margin-top: 1rem; display: none; }
#status { margin: 1rem 0 0; min-height: 1.5em; color: var(--text); }
#status.ok { color: var(--ok); } #status.bad { color: var(--bad); }
</style>
</head>
<body>
<main>
<h1>Send to Tally</h1>
<p>Choose the export to import. It goes straight to Kodi on your home network.</p>
<div class="card">
  <label class="pick">Choose a file<span id="name">{accept_text}</span>
    <input type="file" id="file" accept="{accept}"></label>
  <button id="send" disabled>Send to Kodi</button>
  <progress id="bar" max="100" value="0"></progress>
  <div id="status" role="status"></div>
</div>
</main>
<script>
(function () {
var file = document.getElementById("file"), send = document.getElementById("send"),
    bar = document.getElementById("bar"), statusLine = document.getElementById("status"),
    nameLine = document.getElementById("name");
function say(text, kind) { statusLine.textContent = text; statusLine.className = kind || ""; }
file.onchange = function () {
  var f = file.files[0];
  nameLine.textContent = f ? f.name : {accept_json};
  send.disabled = !f;
  say("");
};
send.onclick = function () {
  var f = file.files[0];
  if (!f) return;
  if (f.size > {max_bytes}) { say("That file is too big to be an export.", "bad"); return; }
  send.disabled = true; file.disabled = true;
  bar.style.display = "block"; say("Sending...");
  var xhr = new XMLHttpRequest();
  xhr.open("POST", location.pathname);
  xhr.setRequestHeader("X-File-Name", encodeURIComponent(f.name));
  xhr.upload.onprogress = function (e) { if (e.lengthComputable) bar.value = 100 * e.loaded / e.total; };
  xhr.onload = function () {
    var reply = {};
    try { reply = JSON.parse(xhr.responseText); } catch (e) {}
    if (xhr.status === 200) {
      bar.value = 100;
      say("Sent. Carry on in Kodi.", "ok");
    } else {
      say(reply.error || "Kodi didn't take it (" + xhr.status + ").", "bad");
      send.disabled = false; file.disabled = false;
    }
  };
  xhr.onerror = function () {
    say("Couldn't reach Kodi. Is Tally still waiting for the file?", "bad");
    send.disabled = false; file.disabled = false;
  };
  xhr.send(f);
};
})();
</script>
</body>
</html>
"""


def new_code():
    return "".join(secrets.choice(CODE_LETTERS) for _ in range(CODE_LENGTH))


def page(accept=(), max_bytes=MAX_BYTES):
    """The upload page's HTML, for files with these extensions (".csv", ...)."""
    accept_text = " or ".join(", ".join(accept).rsplit(", ", 1)) + " file" if accept else "Any file"
    return (PAGE.replace("{accept_text}", html.escape(accept_text))
            .replace("{accept_json}", json.dumps(accept_text).replace("<", "\\u003c"))
            .replace("{accept}", html.escape(",".join(accept), quote=True))
            .replace("{max_bytes}", str(int(max_bytes))))


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "Tally"

    def log_message(self, *args):
        pass

    def _send(self, status, body, content_type):
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status, body):
        self._send(status, json.dumps(body), "application/json")

    def _ours(self):
        receiver = self.server.receiver
        return urllib.parse.urlparse(self.path).path.strip("/") == receiver.code

    def do_GET(self):
        if not self._ours():
            return self._send(404, "Not found", "text/plain; charset=utf-8")
        receiver = self.server.receiver
        self._send(200, page(receiver.accept, receiver.max_bytes), "text/html; charset=utf-8")

    def do_POST(self):
        receiver = self.server.receiver
        if not self._ours():
            self.close_connection = True
            return self._json(404, {"error": "Not found"})
        try:
            length = int(self.headers.get("Content-Length") or "")
        except ValueError:
            self.close_connection = True
            return self._json(411, {"error": "The file's size wasn't sent."})
        if length > receiver.max_bytes:
            self.close_connection = True
            return self._json(413, {"error": "That file is too big to be an export."})
        if receiver.received:
            self.close_connection = True
            return self._json(409, {"error": "Kodi already has a file. Choose Import again to send another."})
        chunks, left = [], length
        while left > 0:
            chunk = self.rfile.read(min(CHUNK, left))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        if left:
            return self._json(400, {"error": "The file didn't arrive whole. Try again."})
        name = urllib.parse.unquote(self.headers.get("X-File-Name") or "").replace("\\", "/").split("/")[-1]
        if not receiver.take(name or "upload", b"".join(chunks)):
            return self._json(409, {"error": "Kodi already has a file. Choose Import again to send another."})
        self._json(200, {"ok": True})


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def server_bind(self):
        # HTTPServer's also looks up this machine's full DNS name, which can take seconds and isn't used.
        http.server.socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


class Receiver:
    """A page to send one file from (see the module docstring). ``start`` serves on ``port``, or
    on any free port when that one is taken (self.port is then the one used)."""

    def __init__(self, port=PORT, accept=(), max_bytes=MAX_BYTES, code=None):
        self.port = port
        self.accept = list(accept)
        self.max_bytes = max_bytes
        self.code = code or new_code()
        self.received = None  # (file name, bytes)
        self.arrived = threading.Event()
        self._lock = threading.Lock()
        self._server = None

    def start(self):
        for port in (self.port, 0):
            try:
                self._server = _Server(("", port), _Handler)
                break
            except OSError:
                if port == 0:
                    raise
        self._server.receiver = self
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, name="tally-upload", daemon=True).start()
        return self

    def take(self, name, data):
        """Keep the file, when it is the first; False when one was already received."""
        with self._lock:
            if self.received is not None:
                return False
            self.received = (name, data)
            self.arrived.set()
            return True

    def url(self, address):
        return "http://{}:{}/{}".format(address, self.port, self.code)

    def stop(self):
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
