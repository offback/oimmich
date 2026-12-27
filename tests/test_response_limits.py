"""Transferred bytes must be bounded before API JSON or an asset reaches memory/disk."""
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fake_immich

SCRIPT = pathlib.Path(__file__).resolve().parent.parent / 'scripts/immich.sh'
ASSET = 'aaaaaaaa-0000-4000-8000-000000000001'
API_LIMIT = 8 * 1024 * 1024
ASSET_LIMIT = 64 * 1024 * 1024
CHUNK = 64 * 1024


class ResponseLimits(unittest.TestCase):
    def setUp(self):
        for binary in ('lua', 'jq', 'curl'):
            if shutil.which(binary) is None:
                self.skipTest(f'{binary} unavailable')
        self.tmp = pathlib.Path(tempfile.mkdtemp(prefix='oimmich-limits-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.server, self.port = fake_immich.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        key = self.tmp / 'key'
        key.write_text('KEY-A\n')
        key.chmod(0o600)
        self.cache = self.tmp / 'cache'
        config = self.tmp / 'config.lua'
        config.write_text('return {server = {url = "http://127.0.0.1:%d", api_key_file = "%s"}, '
                          'cache = {dir = "%s"}}\n' % (self.port, key, self.cache))
        self.config = config

    def stream_oversized(self, endpoint, total, command):
        sent = []
        finished = threading.Event()
        method = 'do_POST' if endpoint == '/api/search/metadata' else 'do_GET'
        original = getattr(fake_immich.Handler, method)

        def serve(handler):
            if endpoint not in handler.path:
                return original(handler)
            count = 0
            try:
                handler.send_response(200)
                handler.send_header('content-type', 'image/jpeg' if endpoint == '/thumbnail' else 'application/json')
                handler.send_header('transfer-encoding', 'chunked')  # no Content-Length
                handler.end_headers()
                while count < total:
                    data = b' ' * min(CHUNK, total - count)
                    handler.wfile.write(('%X\r\n' % len(data)).encode() + data + b'\r\n')
                    handler.wfile.flush()
                    count += len(data)
                handler.wfile.write(b'0\r\n\r\n')
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                sent.append(count)
                finished.set()

        # A peer may reset the keep-alive connection once curl rejects the
        # oversized body. That is expected; suppress the test server's traceback.
        with patch.object(fake_immich.Handler, method, serve), \
                patch.object(fake_immich.FakeImmich, 'handle_error'):
            run = subprocess.run(['bash', str(SCRIPT), command, str(self.config)] +
                                 ([ASSET] if command == 'fetch' else []),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                 text=True, timeout=35)
            self.assertTrue(finished.wait(5), 'server did not finish transfer')
        return run

    def test_older_curl_is_refused_before_any_request(self):
        bindir = self.tmp / 'bin'
        bindir.mkdir()
        shim = bindir / 'curl'
        shim.write_text('#!/bin/sh\nprintf "curl 8.3.0\\n"\n')
        shim.chmod(0o755)
        env = dict(os.environ, PATH=str(bindir) + os.pathsep + os.environ['PATH'])
        result = subprocess.run(['bash', str(SCRIPT), 'albums', str(self.config)],
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('curl 8.4 or newer', result.stderr)
        self.assertEqual(self.server.requests_seen, [])

    def test_chunked_api_stops_before_oversized_json_reaches_shell(self):
        result = self.stream_oversized('/api/albums', API_LIMIT + 2 * CHUNK, 'albums')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('curl: (63)', result.stderr)

    def test_chunked_post_stops_before_oversized_manifest_reaches_shell(self):
        result = self.stream_oversized('/api/search/metadata', API_LIMIT + 2 * CHUNK, 'list')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('curl: (63)', result.stderr)

    def test_chunked_asset_stops_before_oversized_file_is_cached(self):
        result = self.stream_oversized('/thumbnail', ASSET_LIMIT + 2 * CHUNK, 'fetch')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('curl exit 63', result.stderr)
        self.assertEqual(list((self.cache / 'img').iterdir()), [], 'partial download must be removed')


if __name__ == '__main__':
    unittest.main()
