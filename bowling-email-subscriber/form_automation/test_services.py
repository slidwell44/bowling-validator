import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread

from playwright.sync_api import sync_playwright

from form_automation.services import InviteOutcome, accept_invite, decline_invite


class InviteBrowserTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).exists():
                raise unittest.SkipTest("Playwright Chromium is not installed")

    def setUp(self):
        self.release_image = Event()
        self.image_requested = Event()
        self.image_completed = Event()
        release_image = self.release_image
        image_requested = self.image_requested
        image_completed = self.image_completed

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/slow-image":
                    image_requested.set()
                    release_image.wait(20)
                    image_completed.set()
                    self.send_response(204)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                if self.path == "/missing":
                    self.wfile.write(b"<html><body>No response available</body></html>")
                    return
                if self.path == "/unconfirmed":
                    self.wfile.write(
                        b"<html><body><button>Accept</button></body></html>"
                    )
                    return
                self.wfile.write(
                    b"""<html><body>
                    <img src="/slow-image">
                    <button hidden>Accept</button>
                    <script>
                    setTimeout(() => {
                      for (const action of ["Accept", "Decline"]) {
                        const button = document.createElement("button");
                        button.textContent = action;
                        button.onclick = () => setTimeout(() => {
                          document.body.innerHTML =
                            action === "Accept" ? "Accepted" : "Declined";
                        }, 150);
                        document.body.appendChild(button);
                      }
                    }, 150);
                    </script></body></html>"""
                )

            def log_message(self, format, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close_server(self):
        self.release_image.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def test_accepts_dynamic_button_without_waiting_for_slow_image(self):
        started = time.monotonic()
        self.assertEqual(
            accept_invite(self.url, timeout_ms=5000), InviteOutcome.CONFIRMED
        )
        self.assertFalse(self.image_completed.is_set())
        self.assertGreater(time.monotonic() - started, 0)

    def test_declines_dynamic_button(self):
        self.assertEqual(
            decline_invite(self.url, timeout_ms=5000), InviteOutcome.CONFIRMED
        )

    def test_missing_button_is_not_reported_as_success(self):
        self.assertEqual(
            accept_invite(self.url + "/missing", timeout_ms=300),
            InviteOutcome.UNAVAILABLE,
        )

    def test_missing_confirmation_is_not_reported_as_success(self):
        self.assertEqual(
            accept_invite(self.url + "/unconfirmed", timeout_ms=300),
            InviteOutcome.UNCLEAR,
        )
