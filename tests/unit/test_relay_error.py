"""What Publish says when the relay can't be used."""
import http.server
import threading

import pytest

from loadcap import app


@pytest.mark.parametrize("status, body, says", [
    (401, b'{"error": "unauthorized"}', "PUBLISH_TOKEN must be the same (HTTP Error 401"),
    (302, b"", "not the relay, or a login page is in front of it (HTTP Error 302"),
    (200, b"<html>log in</html>", "not the relay, or a login page is in front of it (Expecting value"),
    (500, b"{}", "HTTP Error 500")])
def test_the_likely_cause_comes_first(status, body, says):
    class Relay(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.send_header("Location", "https://example.com/login")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    s = http.server.HTTPServer(("127.0.0.1", 0), Relay)
    threading.Thread(target=s.serve_forever, daemon=True).start()
    try:
        with pytest.raises(Exception) as e:
            app.http_json("POST", "http://127.0.0.1:%d/api/snapshot" % s.server_port, {})
        assert says in app.relay_error(e.value)
    finally:
        s.shutdown()
        s.server_close()
