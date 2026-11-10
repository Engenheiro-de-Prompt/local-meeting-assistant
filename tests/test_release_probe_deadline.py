"""A passive release check must not hang on a slow-trickling local HTTP body."""
import http.client
import pathlib
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import live_meeting_app as app
from test_processing import make_manager


class ReleaseProbeDeadlineTests(unittest.TestCase):
    def test_slow_body_has_total_deadline_and_keeps_safety_latch(self):
        with tempfile.TemporaryDirectory() as tmp:
            manager, _ = make_manager(pathlib.Path(tmp), 'synthetic')
            with patch.object(app.http.client, 'HTTPConnection', side_effect=OSError('synthetic')):
                with self.assertRaises(OSError):
                    with manager._inference('llm'):
                        app._ollama_http_request(11434, b'{}', 100)

            class SlowBody(BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    pass

                def do_GET(self):
                    body = b'{"models":[]}'
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    try:
                        for byte in body:
                            self.wfile.write(bytes([byte]))
                            self.wfile.flush()
                            time.sleep(0.12)
                    except (OSError, ValueError):
                        pass

            server = ThreadingHTTPServer(('127.0.0.1', 0), SlowBody)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            original = http.client.HTTPConnection
            def connection(host, port, timeout):
                self.assertEqual((host, port), ('127.0.0.1', 11434))
                return original('127.0.0.1', server.server_port, timeout=timeout)
            try:
                with patch.object(app, 'LLM_RELEASE_PROBE_TIMEOUT_SECONDS', 0.1, create=True):
                    with patch.object(app.http.client, 'HTTPConnection', side_effect=connection):
                        started = time.monotonic()
                        with self.assertRaises(RuntimeError):
                            manager.reconcile_llm_release()
                        self.assertLess(time.monotonic() - started, 0.6)
                self.assertEqual(manager.resource_guard.failure, 'llm_server_release_unverified')
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=1)


if __name__ == '__main__':
    unittest.main()
