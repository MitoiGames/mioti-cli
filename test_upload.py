"""Network boundary tests for `mioti upload` and `mioti status`."""
import contextlib
import hashlib
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest import mock
import zipfile

import mioti


TOKEN = "mioti_dev_tok_01ARZ3NDEKTSV4RRFFQ69G5FAV_" + "a" * 43


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def read_body(self):
        size = int(self.headers.get("Content-Length", "0"))
        chunks, left = [], size
        while left:
            chunk = self.rfile.read(min(left, 16384))
            if not chunk:
                break
            chunks.append(chunk)
            left -= len(chunk)
        return b"".join(chunks)

    def reply(self, status, value=None, headers=()):
        data = b"" if value is None else json.dumps(value).encode()
        self.send_response(status)
        for name, item in headers:
            self.send_header(name, item)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        body = self.read_body()
        self.server.requests.append(("POST", self.path, dict(self.headers), body))
        if self.server.drop_post:
            self.close_connection = True
            return
        self.reply(self.server.api_status, self.server.create_response,
                   (("Location", "https://do-not-follow.invalid/secret"),) if 300 <= self.server.api_status < 400 else ())

    def do_GET(self):
        self.server.requests.append(("GET", self.path, dict(self.headers), b""))
        self.reply(self.server.api_status, self.server.status_response,
                   (("Location", "https://do-not-follow.invalid/secret"),) if 300 <= self.server.api_status < 400 else ())

    def do_PUT(self):
        body = self.read_body()
        self.server.requests.append(("PUT", self.path, dict(self.headers), body))
        headers = (("Location", "https://do-not-follow.invalid/upload"),) if 300 <= self.server.upload_status < 400 else ()
        self.reply(self.server.upload_status, None, headers)


class Server:
    def __init__(self):
        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.http.daemon_threads = True
        self.http.requests = []
        self.http.drop_post = False
        self.http.api_status = 201
        self.http.upload_status = 200
        self.http.status_response = {"build_id": "build_123", "phase": "scanning"}
        self.http.create_response = {
            "build_id": "build_123",
            "upload": {
                "url": f"https://127.0.0.1:{self.http.server_port}/signed?signature=do-not-print",
                "method": "PUT",
                "headers": {"Content-Type": "application/zip", "x-amz-meta-build": "build_123"},
            },
        }
        self.thread = threading.Thread(target=self.http.serve_forever, daemon=True)
        self.thread.start()

    @property
    def api_url(self):
        return f"http://127.0.0.1:{self.http.server_port}"

    def close(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()


def fake_connection(parts):
    # The upload instruction remains HTTPS and is fully validated. This replaces TLS only at the
    # socket boundary so the local stdlib server can inspect the request.
    return http.client.HTTPConnection(parts.hostname, parts.port, timeout=mioti.HTTP_TIMEOUT)


class CliUploadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.zip = self.root / "build.zip"
        with zipfile.ZipFile(self.zip, "w", zipfile.ZIP_STORED) as archive:
            archive.writestr("index.html", "<script src='./game.js'></script>")
            archive.writestr("game.js", b"x" * (mioti.GIB // 1024 + 123))
        self.server = Server()
        self.addCleanup(self.server.close)
        self.env = mock.patch.dict(os.environ, {"MIOTI_TOKEN": TOKEN, "MIOTI_API_URL": self.server.api_url}, clear=True)
        self.env.start()
        self.addCleanup(self.env.stop)
        self.output = io.StringIO()
        self.capture = contextlib.redirect_stdout(self.output)
        self.capture.__enter__()
        self.addCleanup(self.capture.__exit__, None, None, None)

    def upload(self, notes=None):
        with mock.patch.object(mioti, "connection", side_effect=fake_connection):
            return mioti.upload(self.zip, notes)

    def test_exact_hash_size_streaming_and_auth_boundary(self):
        build_id = self.upload("release candidate")
        self.assertEqual(build_id, "build_123")
        post, put = self.server.http.requests
        request = json.loads(post[3])
        data = self.zip.read_bytes()
        self.assertEqual(request, {"size_bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                                   "notes": "release candidate"})
        self.assertEqual(post[:2], ("POST", "/cli/v1/builds"))
        self.assertEqual(post[2]["Authorization"], "Bearer " + TOKEN)
        self.assertEqual(put[0:2], ("PUT", "/signed?signature=do-not-print"))
        self.assertEqual(put[3], data)
        self.assertGreater(len(data), 1 << 20)
        self.assertNotIn("Authorization", put[2])
        self.assertEqual(put[2]["Content-Type"], "application/zip")
        self.assertEqual(put[2]["x-amz-meta-build"], "build_123")
        self.assertEqual(put[2]["Content-Length"], str(len(data)))
        out = self.output.getvalue()
        self.assertIn("Build build_123 uploaded.", out)
        self.assertIn("mioti status build_123", out)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn("signature", out)

    def test_invalid_zip_stops_before_network(self):
        self.zip.write_bytes(b"not a zip")
        with mock.patch.object(mioti, "api_json") as request:
            with self.assertRaises(ValueError):
                mioti.upload(self.zip)
        request.assert_not_called()
        self.assertEqual(self.server.http.requests, [])

    def test_check_output_cannot_leak_token_or_url(self):
        with zipfile.ZipFile(self.zip, "w") as archive:
            archive.writestr("index.html", f"<script src='https://bucket.invalid/{TOKEN}?signature=secret'></script>")
        self.upload()
        out = self.output.getvalue()
        self.assertIn("[redacted URL]", out)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn("bucket.invalid", out)

    def test_env_validation_and_no_token_option(self):
        cases = [
            ({"MIOTI_API_URL": self.server.api_url}, "MIOTI_TOKEN"),
            ({"MIOTI_TOKEN": "bad", "MIOTI_API_URL": self.server.api_url}, "MIOTI_TOKEN"),
            ({"MIOTI_TOKEN": TOKEN, "MIOTI_API_URL": "http://example.com"}, "HTTPS"),
            ({"MIOTI_TOKEN": TOKEN, "MIOTI_API_URL": "https://user@example.com?q=x"}, "credentials"),
        ]
        for env, message in cases:
            with self.subTest(env=env), mock.patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(ValueError, message):
                    mioti.credentials()
        with mock.patch.object(sys, "argv", ["mioti", "upload", str(self.zip), "--token", TOKEN]):
            with self.assertRaises(SystemExit) as error, contextlib.redirect_stderr(io.StringIO()):
                mioti.main()
        self.assertEqual(error.exception.code, 2)

    def test_refuses_non_https_upload_and_redirects(self):
        self.server.http.create_response["upload"]["url"] = self.server.api_url + "/upload"
        with self.assertRaisesRegex(ValueError, "non-HTTPS"):
            self.upload()
        self.assertEqual([r[0] for r in self.server.http.requests], ["POST"])

        self.server.http.requests.clear()
        self.server.http.create_response["upload"]["url"] = (
            f"https://127.0.0.1:{self.server.http.server_port}/signed")
        self.server.http.upload_status = 307
        with self.assertRaisesRegex(ValueError, "redirect"):
            self.upload()
        self.assertEqual([r[0] for r in self.server.http.requests], ["POST", "PUT"])

        self.server.http.requests.clear()
        self.server.http.api_status = 302
        with self.assertRaisesRegex(ValueError, "redirect"):
            self.upload()
        self.assertEqual([r[0] for r in self.server.http.requests], ["POST"])

    def test_post_is_never_retried(self):
        self.server.http.drop_post = True
        with self.assertRaisesRegex(RuntimeError, "could not be reached"):
            self.upload()
        self.assertEqual([r[0] for r in self.server.http.requests], ["POST"])

    def test_unsafe_upload_instructions_are_refused(self):
        bad = [
            ("method", "POST", "method"),
            ("headers", {"Authorization": "Bearer stolen"}, "unsafe upload header"),
            ("headers", {"X-Test": "ok\r\nAuthorization: bad"}, "header value"),
        ]
        for field, value, message in bad:
            with self.subTest(field=field, value=value):
                self.server.http.requests.clear()
                self.server.http.create_response["upload"] = {
                    "url": f"https://127.0.0.1:{self.server.http.server_port}/signed",
                    "method": "PUT", "headers": {}}
                self.server.http.create_response["upload"][field] = value
                with self.assertRaisesRegex(ValueError, message):
                    self.upload()
                self.assertEqual([r[0] for r in self.server.http.requests], ["POST"])

    def test_status_phases_failure_errors_and_redaction(self):
        with mock.patch.object(mioti, "connection", side_effect=fake_connection):
            value = mioti.status("build_123")
        self.assertEqual(value["phase"], "scanning")
        request = self.server.http.requests[-1]
        self.assertEqual(request[:2], ("GET", "/cli/v1/builds/build_123"))
        self.assertEqual(request[2]["Authorization"], "Bearer " + TOKEN)
        self.assertIn("Build build_123: scanning", self.output.getvalue())

        self.server.http.status_response = {
            "build_id": "build_123", "phase": "failed",
            "failure": {"code": "scan_failed", "message": f"See https://bucket.invalid/{TOKEN}?signature=secret"},
        }
        with mock.patch.object(mioti, "connection", side_effect=fake_connection):
            mioti.status("build_123")
        out = self.output.getvalue()
        self.assertIn("Failure: scan_failed: See [redacted URL]", out)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn("bucket.invalid", out)

        self.server.http.status_response = {"build_id": "other", "phase": "ready"}
        with mock.patch.object(mioti, "connection", side_effect=fake_connection):
            with self.assertRaisesRegex(ValueError, "different build ID"):
                mioti.status("build_123")
        with self.assertRaisesRegex(ValueError, "Build ID is invalid"):
            mioti.status("../secret")

    def test_status_http_errors_have_stable_exit_and_no_leak(self):
        self.server.http.api_status = 503
        self.server.http.status_response = {"error": f"https://bucket.invalid/{TOKEN}?signature=secret"}
        stderr = io.StringIO()
        with mock.patch.object(mioti, "connection", side_effect=fake_connection), \
                mock.patch.object(sys, "argv", ["mioti", "status", "build_123"]), \
                contextlib.redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as error:
                mioti.main()
        self.assertEqual(error.exception.code, 1)
        self.assertEqual(stderr.getvalue(), "Status failed: The MIOTI API returned HTTP 503\n")
        self.assertNotIn(TOKEN, stderr.getvalue())
        self.assertNotIn("bucket.invalid", stderr.getvalue())

        self.server.http.requests.clear()
        self.server.http.api_status = 307
        with mock.patch.object(mioti, "connection", side_effect=fake_connection):
            with self.assertRaisesRegex(ValueError, "redirect"):
                mioti.status("build_123")
        self.assertEqual([request[0] for request in self.server.http.requests], ["GET"])


if __name__ == "__main__":
    unittest.main()
