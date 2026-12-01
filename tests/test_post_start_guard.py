"""post-start against an instance without the marker: no write request."""
import os, sys, threading, json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, "/home/claude")
import replicate_confluence as r
methods = []
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def reply(self, body, ctype="application/json"):
        b = body.encode(); self.send_response(200); self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self):
        methods.append(("GET", self.path))
        if self.path == "/status": return self.reply('{"state":"RUNNING"}')
        if self.path == "/login.action": return self.reply("<html><body>PRODUCTION</body></html>", "text/html")
        self.reply("{}")
    def do_PUT(self): methods.append(("PUT", self.path)); self.reply("{}")
    def do_POST(self): methods.append(("POST", self.path)); self.reply("{}")
srv = ThreadingHTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
os.environ["CONFLUENCE_TOKEN"] = "t"
try:
    r.main(["post-start", "--execute", "--yes", f"http://127.0.0.1:{srv.server_port}"])
except SystemExit as e:
    print("expected stop:", e)
assert methods == [("GET", "/status"), ("GET", "/login.action")], methods
print("POST-START GUARD PASSED: only", methods)
