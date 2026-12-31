"""apps/multipart.py: a restore's upload, sent from disk as it's read."""
import http.server
import threading

import pytest
import requests

from apps.multipart import MultipartFile

CONTENT = bytes(range(256)) * 512  # 128 KiB


@pytest.fixture
def server():
    """Records each request's path and body; /old says the app is at /new."""
    seen = []

    class App(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            moved = self.path == "/old"
            self.send_response(308 if moved else 200)
            if moved:
                self.send_header("Location", "/new")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), App)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield type("Server", (), {"url": f"http://127.0.0.1:{httpd.server_port}", "seen": seen})
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def body(tmp_path):
    path = tmp_path / "backup.zip"
    path.write_bytes(CONTENT)
    body = MultipartFile(str(path), "file", "backup.zip", "application/zip", fields={"app": "tautulli"})
    yield body
    body.close()


def test_the_field_and_the_file_arrive_whole(server, body):
    requests.post(f"{server.url}/new", data=body, headers={"Content-Type": body.content_type}, timeout=5)
    [(_path, sent)] = server.seen
    assert sent.startswith(b"--") and b'name="app"\r\n\r\ntautulli\r\n' in sent
    assert b'name="file"; filename="backup.zip"\r\nContent-Type: application/zip\r\n\r\n' + CONTENT + b"\r\n--" in sent


def test_the_whole_body_is_sent_again_after_a_redirect(server, body):
    # As from a proxy that sends http:// on to https:// with a 308.
    res = requests.post(f"{server.url}/old", data=body, headers={"Content-Type": body.content_type}, timeout=5)
    assert res.status_code == 200
    (first, sent), (second, again) = server.seen
    assert (first, second) == ("/old", "/new") and again == sent and CONTENT in again


def test_only_the_start_can_be_gone_back_to(body):
    body.read(10)
    assert body.tell() == 10
    with pytest.raises(ValueError):
        body.seek(5)
    body.seek(0)
    assert body.tell() == 0 and len(body.read()) == len(body)
