"""Local dashboard tests: real HTTP round trips against a fake listings API (offline)."""
import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dashboard import server as dashboard  # noqa: E402

FUNCTION_KEY = "test-function-key-42"

LISTING = {
    "key": "city24:1", "source": "city24", "url": "https://www.city24.lv/real-estate/1",
    "district": "Mārupe", "price": 190000, "area_m2": 78, "rooms": 4,
    "first_seen": "2026-12-01T10:00:00+00:00", "last_seen": "2026-12-10T10:00:00+00:00",
    "score": 0.834, "valuation": "under (-12% vs marupe median 2,450 €/m²)",
    "adviser": None, "bucket": "marupe", "ppm2": 2435.9, "features": {},
}


class _FakeListingsAPI(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.server.requests.append(self.headers)
        status, body = self.server.reply
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:
        pass


def _serve(server: ThreadingHTTPServer) -> None:
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()


class DashboardTests(unittest.TestCase):
    def setUp(self):
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), _FakeListingsAPI)
        self.api.requests = []
        self.api.reply = (200, "[]")
        _serve(self.api)
        self.addCleanup(self.api.server_close)
        self.addCleanup(self.api.shutdown)

        api_url = f"http://127.0.0.1:{self.api.server_address[1]}/api/listings"
        self.app = dashboard.make_server(dashboard.Config(api_url, FUNCTION_KEY), port=0)
        _serve(self.app)
        self.addCleanup(self.app.server_close)
        self.addCleanup(self.app.shutdown)

    def get(self, path: str, host: str | None = None) -> tuple[int, dict, str]:
        conn = http.client.HTTPConnection("127.0.0.1", self.app.server_address[1], timeout=10)
        try:
            conn.putrequest("GET", path, skip_host=True)
            conn.putheader("Host", host or f"127.0.0.1:{self.app.server_address[1]}")
            conn.endheaders()
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read().decode("utf-8")
        finally:
            conn.close()

    def test_empty_store_shows_empty_state_text(self):
        status, _, body = self.get("/listings")
        self.assertEqual(status, 200)
        self.assertIn("No listings stored yet", body)

    def test_populated_store_renders_listing_fields_with_safe_source_link(self):
        self.api.reply = (200, json.dumps([LISTING]))
        status, _, body = self.get("/listings")
        self.assertEqual(status, 200)
        for expected in ("Mārupe", "4 rooms", "190 000 €", "78 m²", "2 436 €/m²", "0.83",
                         "under (-12% vs marupe median 2,450 €/m²)"):
            self.assertIn(expected, body)
        self.assertIn('href="https://www.city24.lv/real-estate/1"', body)
        self.assertIn('rel="noopener noreferrer"', body)
        self.assertNotIn("No listings stored yet", body)

    def test_function_key_sent_to_api_but_never_to_the_browser(self):
        self.api.reply = (200, json.dumps([LISTING]))
        responses = [self.get(path) for path in ("/", "/app.js", "/style.css", "/listings")]
        self.api.reply = (401, '{"error": "unauthorized"}')
        responses.append(self.get("/listings"))

        self.assertEqual(self.api.requests[0].get("x-functions-key"), FUNCTION_KEY)
        for status, headers, body in responses:
            self.assertNotIn(FUNCTION_KEY, body)
            self.assertNotIn(FUNCTION_KEY, json.dumps(headers))

    def test_api_failures_render_visible_error_state(self):
        cases = {
            "server error": ((500, '{"error": "boom"}'), "HTTP 500"),
            "rejected key": ((401, '{"error": "unauthorized"}'), "HOMESCOUT_FUNCTION_KEY"),
            "not a list": ((200, '{"listings": []}'), "unexpected response"),
            "not json": ((200, "<html>oops</html>"), "not JSON"),
        }
        for name, (reply, message) in cases.items():
            with self.subTest(name):
                self.api.reply = reply
                status, _, body = self.get("/listings")
                self.assertEqual(status, 502)
                self.assertIn('role="alert"', body)
                self.assertIn("Could not load listings", body)
                self.assertIn(message, body)

    def test_unreachable_api_renders_visible_error_state(self):
        self.api.shutdown()
        self.api.server_close()
        status, _, body = self.get("/listings")
        self.assertEqual(status, 502)
        self.assertIn('role="alert"', body)
        self.assertIn("Could not reach the listings API", body)

    def test_scraped_listing_text_is_escaped_and_unsafe_links_dropped(self):
        hostile = dict(LISTING, district="<script>alert(1)</script>", source="<b>ss</b>",
                       valuation='"><img src=x onerror=alert(1)>', url="javascript:alert(1)")
        self.api.reply = (200, json.dumps([hostile]))
        status, _, body = self.get("/listings")
        self.assertEqual(status, 200)
        self.assertNotIn("<script>", body)
        self.assertNotIn("<img", body)
        self.assertNotIn("<b>", body)
        self.assertNotIn("javascript:", body.lower())
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", body)
        self.assertIn("&quot;&gt;&lt;img src=x onerror=alert(1)&gt;", body)

    def test_page_shows_loading_state_under_restrictive_csp(self):
        status, headers, body = self.get("/")
        self.assertEqual(status, 200)
        self.assertIn("Loading listings", body)
        self.assertIn('<script src="/app.js"', body)
        self.assertIn("script-src 'self'", headers["Content-Security-Policy"])

    def test_server_is_loopback_only_and_rejects_foreign_host_headers(self):
        self.assertEqual(self.app.server_address[0], "127.0.0.1")
        status, _, _ = self.get("/listings", host="attacker.example")
        self.assertEqual(status, 403)
        self.assertEqual(self.api.requests, [])


class ConfigTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.env_file = Path(tmp.name) / ".env"

    def test_reads_env_file_with_comments_and_quotes(self):
        self.env_file.write_text(
            "\ufeff# local only\n"
            "HOMESCOUT_LISTINGS_URL=https://example.invalid/api/listings   # endpoint\n"
            'export HOMESCOUT_FUNCTION_KEY="abc==#1"\n',
            encoding="utf-8",
        )
        config = dashboard.load_config(self.env_file, {})
        self.assertEqual(config.listings_url, "https://example.invalid/api/listings")
        self.assertEqual(config.function_key, "abc==#1")

    def test_process_environment_overrides_env_file(self):
        self.env_file.write_text("HOMESCOUT_LISTINGS_URL=https://file.invalid/api/listings\n",
                                 encoding="utf-8")
        config = dashboard.load_config(
            self.env_file, {"HOMESCOUT_LISTINGS_URL": "http://localhost:7071/api/listings"})
        self.assertEqual(config.listings_url, "http://localhost:7071/api/listings")
        self.assertEqual(config.function_key, "")

    def test_missing_or_non_http_url_is_rejected(self):
        for content in ("", "HOMESCOUT_LISTINGS_URL=file:///etc/passwd\n"):
            with self.subTest(content=content):
                self.env_file.write_text(content, encoding="utf-8")
                with self.assertRaises(dashboard.ConfigError):
                    dashboard.load_config(self.env_file, {})


if __name__ == "__main__":
    unittest.main()
