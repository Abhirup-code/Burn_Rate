"""Exit 1 says the budget is spent. A reply nobody could read is exit 2."""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from gate import budget_gate, slo_report


@pytest.fixture
def serve():
    servers = []

    def start(body: bytes, length: int | None = None) -> str:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Length", str(length or len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        servers.append((server, thread))
        return f"http://127.0.0.1:{server.server_port}"

    yield start
    for server, thread in servers:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize("tool", [budget_gate, slo_report], ids=["gate", "report"])
@pytest.mark.parametrize(
    ("body", "length"),
    [
        (b"[]", None),
        (b'"ok"', None),
        (b'{"status": "success", "data": null}', None),
        (b'{"status": "success", "data": {}}', None),
        (b'{"status": "suc', 500),  # the connection drops half way
        (b"<html>Sign in</html>", None),
    ],
)
def test_a_reply_that_is_not_prometheus_is_exit_2(tool, body, length, serve, capsys):
    assert tool.main(["--prometheus", serve(body, length)]) == 2
    out = capsys.readouterr()
    assert "Could not read" in out.out + out.err
