"""Run the post-start steps against a mock Confluence REST server."""
import json, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, "/home/claude")
import replicate_confluence as r
r.time.sleep = lambda s: None

log = []
state = {"status": ["STARTING", "RUNNING"], "job": {"id": "old", "stage": "COMPLETE", "progress": 100}, "polls": 0}
scheme = {"colorSchemeModelLight": {"topBarColor": "#0049B0", "linkColor": "#0052CC"},
          "colorSchemeModelDark": {"topBarColor": "#1D2125", "linkColor": "#579DFF"}}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def send(self, code, obj):
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers(); self.wfile.write(body)
    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n)) if n else None
    def auth_ok(self):
        return self.headers.get("Authorization") == "Bearer secret-token"
    def do_GET(self):
        log.append(("GET", self.path))
        if self.path == "/login.action":
            html = ("<html><body>" + (state.get("marker", "") ) + "<p>login</p></body></html>").encode()
            self.send_response(200); self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(html))); self.end_headers(); self.wfile.write(html); return
        if self.path == "/status":
            return self.send(200, {"state": state["status"].pop(0) if len(state["status"]) > 1 else state["status"][0]})
        if not self.auth_ok(): return self.send(401, {"message": "no auth"})
        if self.path == "/rest/api/color-scheme": return self.send(200, scheme)
        if self.path == "/rest/plugins/1.0/installed-marketplace":
            return self.send(200, {"plugins": [
                {"key": "com.example.free", "name": "Free App", "usesLicensing": False},
                {"key": "com.example.paid", "name": "Paid App", "usesLicensing": True},
                {"key": "com.example.bad", "name": "Bad App", "usesLicensing": True}]})
        if self.path == "/rest/rebuildindex/latest/job":
            if state["job"]["id"] == "new":
                state["polls"] += 1
                state["job"]["progress"] = min(100, state["polls"] * 40)
                state["job"]["stage"] = "COMPLETE" if state["job"]["progress"] == 100 else "REBUILDING"
            return self.send(200, state["job"])
        self.send(404, {"message": "not found"})
    def do_PUT(self):
        b = self.body(); log.append(("PUT", self.path, b, self.headers.get("Content-Type")))
        if not self.auth_ok(): return self.send(401, None)
        if self.path == "/rest/api/color-scheme":
            scheme.update(b); return self.send(200, scheme)
        if self.path.endswith("-key/license"):
            if "bad" in self.path: return self.send(400, {"subCode": "upm.plugin.license.error.invalid.license"})
            return self.send(200, {"valid": True})
        self.send(404, None)
    def do_POST(self):
        b = self.body(); log.append(("POST", self.path, b))
        if self.path == "/rest/prototype/latest/index/reindex":
            state["job"] = {"id": "new", "stage": "REBUILDING", "progress": 0}
            return self.send(202, None)  # no job ID in the response: script must wait for a new ID
        self.send(404, None)

srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = f"http://127.0.0.1:{srv.server_port}"

# Dry run: reads, no writes.
dry = r.ConfluenceApi(url, "secret-token", dry_run=True)
r.set_top_bar_colour(dry, "#FF3300"); r.install_app_licenses(dry, []); r.reindex(dry, True, 60)
assert not [e for e in log if e[0] != "GET"], log
assert scheme["colorSchemeModelLight"]["topBarColor"] == "#0049B0"

api = r.ConfluenceApi(url, "secret-token", dry_run=False)
r.wait_until_running(api, 60)
try:
    r.check_test_instance(api)   # no marker: must stop
except SystemExit as e:
    print("expected stop:", str(e)[:70])
else:
    raise AssertionError("no marker accepted")
state["marker"] = r.TEST_INSTANCE_MARKER + "\r\n<div id=banner>DEV</div>"
r.check_test_instance(api)
r.set_top_bar_colour(api, "#FF3300")
assert scheme["colorSchemeModelLight"]["topBarColor"] == "#FF3300" and scheme["colorSchemeModelDark"]["topBarColor"] == "#FF3300"
assert scheme["colorSchemeModelLight"]["linkColor"] == "#0052CC"

answers = iter(["BAD", "AAAB  lic\nense=="])
asked = []
try:
    r.install_app_licenses(api, [], prompt=lambda q: (asked.append(q), next(answers))[1])
except SystemExit as e:
    print("expected failure:", e)
assert len(asked) == 2 and "Free App" not in "".join(asked), asked
lic = [e for e in log if e[0] == "PUT" and "paid" in e[1]][0]
assert lic[2] == {"rawLicense": "AAABlicense=="} and lic[3] == "application/vnd.atl.plugins+json", lic

r.reindex(api, wait=True, timeout=60, poll=0)
assert state["job"]["progress"] == 100

bad = r.ConfluenceApi(url, "wrong", dry_run=False)
try:
    r.set_top_bar_colour(bad, "#FF3300")
except r.ApiError as e:
    print("expected auth error:", e)
print("API TESTS PASSED")
