"""Offline release reconciliation: temporary sessions and synthetic HTTP only."""
import http.client
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import live_meeting_app as app
from resource_guard import ResourceGuard

REASON = 'llm_server_release_unverified'
HEALTHY = dict(cpu_percent=1, ram_available_mib=22000, ram_total_mib=32000,
               memory_pressure='normal', disk_free_mib=9000, swap_out_mib=0)


class GuardRecoveryTests(unittest.TestCase):
    def test_conditional_clear_preserves_manual_pause_pressure_and_cooldown(self):
        clock = [100.0]
        guard = ResourceGuard(clock=lambda: clock[0])
        guard.update({**HEALTHY, 'memory_pressure': 'critical'})
        guard.update(HEALTHY)
        guard.set_recording_only(True)
        guard.fail(REASON)
        before = (guard.level, guard.reason, guard.good_since, guard.changed_at)
        self.assertTrue(guard.clear_failure(REASON))
        self.assertEqual(before, (guard.level, guard.reason, guard.good_since, guard.changed_at))
        self.assertEqual(guard.snapshot()['reason'], 'user_recording_only')
        guard.set_recording_only(False)
        self.assertFalse(guard.allowed('whisper'))
        clock[0] += 60
        guard.update(HEALTHY)
        self.assertEqual(guard.snapshot()['level'], 3)
        guard.fail('audio_safety_error')
        self.assertFalse(guard.clear_failure(REASON))
        self.assertEqual(guard.snapshot()['reason'], 'audio_safety_error')
        self.assertFalse(guard.clear_failure(''))


class ManagerRecoveryTests(unittest.TestCase):
    def setUp(self):
        from test_processing import make_manager
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.manager, _ = make_manager(pathlib.Path(self.tmp.name), 'synthetic')
        self.manager.session['resource_deferred'] = True
        self.fail_request()

    def fail_request(self):
        # Exercise the real inference failure path, mock only HTTP transport.
        with patch.object(app.http.client, 'HTTPConnection', side_effect=OSError('synthetic')):
            with self.assertRaises(OSError):
                with self.manager._inference('llm'):
                    app._ollama_http_request(11434, b'{}', 100)

    def response(self, raw=b'{"models":[]}', status=200):
        connection = Mock()
        connection.getresponse.return_value.status = status
        connection.getresponse.return_value.read.return_value = raw
        return connection

    def test_empty_models_verifies_same_port_and_allows_explicit_resume(self):
        connection = self.response()
        with patch.object(app.http.client, 'HTTPConnection', return_value=connection) as factory:
            status = self.manager.reconcile_llm_release()
        factory.assert_called_once_with('127.0.0.1', 11434, timeout=2)
        connection.request.assert_called_once_with('GET', '/api/ps', headers={'Accept': 'application/json'})
        connection.close.assert_called_once()
        self.assertTrue(status['resource_guard']['transcription_allowed'])
        self.assertEqual(status['resource_guard']['llm_release_state'], 'verified_no_models')
        self.assertTrue(status['pending_final_processing'])
        self.assertFalse(status['processing_worker_alive'])
        self.assertEqual(self.manager.session['next_chunk'], 0)


    def test_new_llm_failure_does_not_overwrite_other_safety_failure(self):
        self.manager.resource_guard.clear_failure(REASON)
        def failed_transport(*args, **kwargs):
            self.manager.resource_guard.fail('audio_safety_error')
            raise OSError('synthetic disconnect')
        with patch.object(app.http.client, 'HTTPConnection', side_effect=failed_transport):
            with self.assertRaises(OSError):
                with self.manager._inference('llm'):
                    app._ollama_http_request(11434, b'{}', 100)
        self.assertEqual(self.manager.resource_guard.failure, 'audio_safety_error')
        with patch.object(app.http.client, 'HTTPConnection') as connection:
            with self.assertRaises(RuntimeError):
                self.manager.reconcile_llm_release()
            connection.assert_not_called()

    def test_rejects_nonempty_schema_errors_oversize_and_http_errors(self):
        cases = [(b'{"models":[{"name":"busy"}]}', 200), (b'{}', 200),
                 (b'{"models":null}', 200), (b'{"models":{}}', 200),
                 (b'{"models":false}', 200), (b'[]', 200), (b'null', 200),
                 (b'{"models":[],"unexpected":1}', 200),
                 (b'{"models":[],"models":[]}', 200), (b'{"models":NaN}', 200),
                 (b'not json', 200), (b'\xff', 200),
                 (b'{"models":[]}' + b' ' * 65536, 200), (b'{"models":[]}', 302),
                 (b'{"models":[]}', 500)]
        for raw, status in cases:
            with self.subTest(raw=raw[:60], status=status):
                connection = self.response(raw, status)
                with patch.object(app.http.client, 'HTTPConnection', return_value=connection):
                    with self.assertRaises(RuntimeError):
                        self.manager.reconcile_llm_release()
                self.assertEqual(self.manager.resource_guard.failure, REASON)
                self.assertFalse(self.manager.resource_guard.allowed('whisper'))
                connection.close.assert_called_once()
        for error in (TimeoutError(), ConnectionRefusedError(), http.client.BadStatusLine('synthetic')):
            connection = self.response()
            connection.getresponse.side_effect = error
            with patch.object(app.http.client, 'HTTPConnection', return_value=connection):
                with self.assertRaises(RuntimeError):
                    self.manager.reconcile_llm_release()
            self.assertEqual(self.manager.resource_guard.failure, REASON)
            connection.close.assert_called_once()

    def test_rejects_wrong_port_or_inference_before_probing(self):
        for port in (11435, 80, '11434', True, None):
            self.manager.session['ollama_port'] = port
            with patch.object(app.http.client, 'HTTPConnection') as factory:
                with self.assertRaises(RuntimeError):
                    self.manager.reconcile_llm_release()
                factory.assert_not_called()
        self.manager.session['ollama_port'] = 11434
        self.manager._inference_lock.acquire()
        try:
            with patch.object(app.http.client, 'HTTPConnection') as factory:
                with self.assertRaises(RuntimeError):
                    self.manager.reconcile_llm_release()
                factory.assert_not_called()
        finally:
            self.manager._inference_lock.release()

    def test_stale_probe_cannot_clear_new_llm_failure_even_same_port_reason(self):
        generation = self.manager._llm_failure_generation
        connection = self.response()
        def new_failure(_limit):
            self.manager.resource_guard.clear_failure(REASON)
            self.fail_request()
            return b'{"models":[]}'
        connection.getresponse.return_value.read.side_effect = new_failure
        with patch.object(app.http.client, 'HTTPConnection', return_value=connection):
            with self.assertRaises(RuntimeError):
                self.manager.reconcile_llm_release()
        self.assertGreater(self.manager._llm_failure_generation, generation)
        self.assertEqual(self.manager.resource_guard.failure, REASON)

    def test_context_changes_and_other_failures_during_probe_fail_closed(self):
        mutations = [lambda m: m.session.update(ollama_port=11435),
                     lambda m: setattr(m, 'session', dict(m.session)),
                     lambda m: m.session.update(session_id='different'),
                     lambda m: m.resource_guard.fail('audio_safety_error'),
                     lambda m: setattr(m, '_inference_kind', 'whisper')]
        for mutate in mutations:
            with self.subTest(mutate=mutate):
                original = dict(self.manager.session)
                connection = self.response()
                def changed(_limit):
                    # Another thread must be able to acquire the manager lock.
                    import threading
                    acquired = threading.Event()
                    def inspect():
                        with self.manager.lock:
                            acquired.set()
                    thread = threading.Thread(target=inspect)
                    thread.start()
                    self.assertTrue(acquired.wait(1), 'probe held manager lock')
                    thread.join(1)
                    mutate(self.manager)
                    return b'{"models":[]}'
                connection.getresponse.return_value.read.side_effect = changed
                with patch.object(app.http.client, 'HTTPConnection', return_value=connection):
                    with self.assertRaises(RuntimeError):
                        self.manager.reconcile_llm_release()
                self.assertTrue(self.manager.resource_guard.failure)
                self.manager.session = original
                self.manager._inference_kind = None
                self.manager.resource_guard.fail(REASON)

    def test_probe_has_absolute_deadline_even_when_response_keeps_dripping(self):
        import http.server
        import threading
        import time
        entered = threading.Event()
        class Drip(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_args):
                pass
            def do_GET(self):
                self.send_response(200)
                self.send_header('Content-Length', '314')
                self.end_headers()
                entered.set()
                try:
                    for _ in range(300):
                        self.wfile.write(b' ')
                        self.wfile.flush()
                        time.sleep(.01)
                    self.wfile.write(b'{"models":[]}')
                except (OSError, ValueError):
                    pass
        server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Drip)
        server.daemon_threads = True
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        original_connection = http.client.HTTPConnection
        def loopback(host, port, **kwargs):
            self.assertEqual((host, port), ('127.0.0.1', 11434))
            return original_connection(host, server.server_port, **kwargs)
        try:
            started = time.monotonic()
            with patch.object(app, 'LLM_RELEASE_PROBE_TIMEOUT_SECONDS', .15, create=True), patch.object(app.http.client, 'HTTPConnection', side_effect=loopback):
                with self.assertRaises(RuntimeError):
                    self.manager.reconcile_llm_release()
            self.assertTrue(entered.is_set())
            self.assertLess(time.monotonic() - started, .8)
            self.assertEqual(self.manager.resource_guard.failure, REASON)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(1)

    def test_verified_release_preserves_manual_pause_and_pressure(self):
        self.manager.resource_guard.enabled = True
        self.manager.resource_guard.update({**HEALTHY, 'memory_pressure': 'critical'})
        self.manager.resource_guard.update(HEALTHY)
        self.manager.resource_guard.set_recording_only(True)
        guard = self.manager.resource_guard
        before = (guard.level, guard.good_since, guard.changed_at)
        with patch.object(app.http.client, 'HTTPConnection', return_value=self.response()):
            status = self.manager.reconcile_llm_release()
        self.assertEqual(guard.failure, '')
        self.assertEqual(before, (guard.level, guard.good_since, guard.changed_at))
        self.assertEqual(status['resource_guard']['reason'], 'user_recording_only')
        self.assertFalse(status['resource_guard']['transcription_allowed'])
        self.assertTrue(status['pending_final_processing'])


if __name__ == '__main__':
    unittest.main()
