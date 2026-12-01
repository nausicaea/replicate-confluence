"""Test the ntfy notifications with a mock ntfy server."""
import base64, os, subprocess, sys, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
sys.path.insert(0, "/home/claude")
import replicate_confluence as r

got = []
class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        got.append((self.path, dict(self.headers), body))
        self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
server = f"http://127.0.0.1:{srv.server_port}"
hosts = ["10.0.0.1", "10.0.0.2", "10.0.0.3", "10.0.0.4"]
os.environ["NTFY_TOKEN"] = "tk_test"
os.environ["NTFY_TOPIC"] = "conf-test_1"
os.environ["NTFY_SERVER"] = server

# 1. Success: patch the command, so that no SSH runs.
r.run_replicate = lambda args: print("(replicate ran)")
r.main(["replicate", "-A", "-K", "--rsync-dry-run", "--execute", *hosts])
path, headers, body = got[-1]
assert path == "/conf-test_1" and headers["Title"] == "Complete: Confluence replication to 10.0.0.3", headers
assert headers["Authorization"] == "Bearer tk_test" and headers["Tags"] == "white_check_mark" and headers["Priority"] == "default"
assert "actions: attachments, keys, rsync dry run" in body and "Duration: 0:00:0" in body, body

# 2. Failure: CalledProcessError becomes SystemExit, and a high-priority notification.
def fail(args): raise subprocess.CalledProcessError(23, ["ssh", "root@x", "rsync ..."])
r.run_replicate = fail
try:
    r.main(["replicate", "-A", "--execute", *hosts])
except SystemExit as e:
    print("exit:", e)
path, headers, body = got[-1]
assert headers["Title"].startswith("FAILED:") and headers["Priority"] == "high" and headers["Tags"] == "x"
assert "exit code 23" in body, body

# 3. Non-ASCII title (RFC 2047) and long message (truncated under 4096 bytes).
n = r.Notifier(server + "/t", None)
n.send("Wartung verfügbar", "ü" * 5000)
path, headers, body = got[-1]
assert base64.b64decode(headers["Title"][10:-2]).decode() == "Wartung verfügbar", headers["Title"]
assert len(body.encode()) <= 4100 and body.endswith("[...]") and "Authorization" not in headers

# 4. Dry run: nothing is sent. No topic: nothing is sent.
count = len(got)
r.run_replicate = lambda args: None
r.main(["replicate", "-A", *hosts])
assert len(got) == count

# 5. Server not reachable: warning only.
r.Notifier("http://127.0.0.1:9/t").send("x", "y")

# 6. No topic in the environment: nothing is sent.
count = len(got)
del os.environ["NTFY_TOPIC"]
r.main(["replicate", "-A", "--execute", *hosts])
assert len(got) == count

# 7. Other variable names with the --ntfy-*-env options.
os.environ["MY_TOPIC"] = "other_topic"; os.environ["MY_SERVER"] = server + "/"
r.main(["replicate", "-A", "--execute", "--ntfy-topic-env", "MY_TOPIC", "--ntfy-server-env", "MY_SERVER", *hosts])
assert got[-1][0] == "/other_topic", got[-1][0]

# 8. Invalid values stop the script, without showing the topic.
for var, value in (("NTFY_TOPIC", "bad/topic"), ("NTFY_SERVER", "ftp://x")):
    os.environ["NTFY_TOPIC"] = "conf-test_1"; os.environ["NTFY_SERVER"] = server
    os.environ[var] = value
    try:
        r.main(["replicate", "-A", "--execute", *hosts])
    except SystemExit as e:
        print("expected stop:", e); assert "bad/topic" not in str(e)
    else:
        raise AssertionError(var)

print("NTFY TESTS PASSED")
