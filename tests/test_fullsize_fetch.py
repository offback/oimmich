#!/usr/bin/env python3
"""One photo fetch: the preview, and the fullsize redirect behind it.

Immich answers `?size=fullsize` with a 302 whose Location is either relative to
the request path (`original?` — what the reference server does) or an absolute,
signed object-storage URL. curl -L would follow both while carrying the
`x-api-key` header, so the fetch follows them by hand: same server, re-request
with the key; any other host, refuse. These cases assert exactly that.
"""
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
import threading
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fake_immich

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "immich.sh"
ASSET = "aaaaaaaa-0000-4000-8000-000000000001"
THUMB_BYTES = len(((pathlib.Path(__file__).resolve().parent / "assets" / "thumb.jpg")).read_bytes())

CONFIG = """return {{
  server = {{ url = "http://127.0.0.1:{port}", api_key_file = "{key}" }},
  source = {{ mode = "newest" }},
  sizing = {{ quality = "{quality}" }},
  display = {{ seconds_per_photo = 3, idle_seconds = 0 }},
  cache = {{ dir = "{cache}" }},
}}
"""


class FullsizeFetch(unittest.TestCase):
    def setUp(self):
        for tool in ("lua", "jq", "curl"):
            if shutil.which(tool) is None:
                self.skipTest("%s is not on PATH" % tool)
        self.server, self.port = fake_immich.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def write_config(self, quality="preview"):
        """A throwaway key, cache and config. Returns (config path, cache dir)."""
        tmp = pathlib.Path(tempfile.mkdtemp(prefix="oimmich-fetch-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        key_file = tmp / "key"
        key_file.write_text("KEY-A\n")
        key_file.chmod(0o600)
        cache = tmp / "cache"
        cache.mkdir()
        config = tmp / "config.lua"
        config.write_text(CONFIG.format(port=self.port, key=key_file,
                                       quality=quality, cache=cache))
        return config, cache

    def fetch_with(self, config):
        """One fetch against an existing config. Returns the CompletedProcess."""
        return subprocess.run(["bash", str(SCRIPT), "fetch", str(config), ASSET],
                              capture_output=True, text=True, timeout=60)

    def test_old_download_cannot_publish_after_account_switch(self):
        config, cache = self.write_config()
        entered, release = threading.Event(), threading.Event()
        original = fake_immich.Handler.do_GET
        downloads = []

        def delayed(handler):
            if '/thumbnail' in handler.path:
                key = handler.headers.get('x-api-key')
                downloads.append(key)
                if key == 'KEY-A':
                    entered.set()
                    release.wait(15)
            original(handler)

        with patch.object(fake_immich.Handler, 'do_GET', delayed), \
                patch.dict(fake_immich.LIBS, {'KEY-C': fake_immich.LIBS['KEY-A']}):
            with subprocess.Popen(['bash', SCRIPT, 'fetch', config, ASSET],
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE) as old:
                try:
                    self.assertTrue(entered.wait(5))
                    (config.parent / 'key').write_text('KEY-C\n')
                    subprocess.run(['bash', SCRIPT, 'list', config], check=True,
                                   capture_output=True, timeout=8)
                finally:
                    release.set()
                out, _ = old.communicate(timeout=10)
            self.assertEqual(list((cache / 'img').iterdir()), [])
            self.assertFalse(out)
            fresh = self.fetch_with(config)
            self.assertEqual(fresh.returncode, 0, fresh.stderr)
            self.assertEqual(downloads, ['KEY-A', 'KEY-C'])

    def run_fetch(self, quality="preview", redirect=None):
        """Fetch one asset. Returns (returncode, stdout, stderr, cached files)."""
        self.server.fullsize_redirect = redirect
        self.server.requests_seen.clear()
        config, cache = self.write_config(quality)
        proc = self.fetch_with(config)
        images = sorted(p.name for p in (cache / "img").glob("*")
                        if p.suffix != ".json") if (cache / "img").exists() else []
        return proc.returncode, proc.stdout, proc.stderr, images

    def run_check(self, quality="preview", redirect=None, deny_original=False):
        """Run the install check. Returns the CompletedProcess."""
        self.server.fullsize_redirect = redirect
        self.server.deny_original = deny_original
        self.server.requests_seen.clear()
        config, _ = self.write_config(quality)
        return subprocess.run(["bash", str(SCRIPT), "check", str(config)],
                              capture_output=True, text=True, timeout=60)

    def test_preview_is_fetched_without_a_redirect(self):
        rc, out, err, images = self.run_fetch()
        self.assertEqual(rc, 0, err)
        self.assertEqual(images, [ASSET + ".jpg"], err)
        self.assertEqual(len(out.splitlines()), 2, out)   # path + caption json

    def test_a_relative_fullsize_redirect_is_followed_on_the_same_host(self):
        # What im.gearcc.com actually answers: `location: original?`, no leading
        # slash, resolved against /api/assets/<id>/thumbnail.
        rc, out, err, images = self.run_fetch(quality="fullsize", redirect="original?")
        self.assertEqual(rc, 0, err)
        self.assertEqual(images, [ASSET + ".jpg"], err)
        self.assertIn("/api/assets/%s/original" % ASSET,
                      "\n".join(self.server.requests_seen))

    def test_an_absolute_redirect_to_the_same_host_is_followed(self):
        rc, out, err, images = self.run_fetch(
            quality="fullsize",
            redirect="http://127.0.0.1:%d/api/assets/%s/original" % (self.port, ASSET))
        self.assertEqual(rc, 0, err)
        self.assertEqual(images, [ASSET + ".jpg"], err)

    def test_a_redirect_to_another_host_is_refused_before_any_request(self):
        # The key must not travel to a signed S3 URL or anywhere else. The second
        # server is there to prove nothing was sent to it.
        other, other_port = fake_immich.start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        rc, out, err, images = self.run_fetch(
            quality="fullsize",
            redirect="http://127.0.0.1:%d/steal-key" % other_port)
        self.assertNotEqual(rc, 0, "an off-server redirect must fail loudly")
        self.assertIn("another host", err)
        self.assertEqual(images, [], "nothing may be cached from a refused redirect")
        self.assertEqual(other.requests_seen, [],
                         "the api key must never be sent to the redirect target")

    def test_credentials_in_redirect_authority_are_refused(self):
        other, other_port = fake_immich.start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        rc, _, err, images = self.run_fetch(
            quality="fullsize",
            redirect="http://127.0.0.1:%d@127.0.0.1:%d/steal-key" % (self.port, other_port))
        self.assertNotEqual(rc, 0)
        self.assertIn("another host", err)
        self.assertEqual(images, [])
        self.assertEqual(other.requests_seen, [])

    def test_dot_segments_cannot_escape_the_configured_origin(self):
        other, other_port = fake_immich.start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        rc, _, err, images = self.run_fetch(
            quality="fullsize",
            redirect="http://127.0.0.1:%d/../steal-key" % other_port)
        self.assertNotEqual(rc, 0)
        self.assertIn("another host", err)
        self.assertEqual(images, [])
        self.assertEqual(other.requests_seen, [])

    def test_scheme_relative_redirect_is_refused(self):
        other, other_port = fake_immich.start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        rc, _, err, images = self.run_fetch(
            quality="fullsize", redirect="//127.0.0.1:%d/steal-key" % other_port)
        self.assertNotEqual(rc, 0)
        self.assertIn("another host", err)
        self.assertEqual(images, [])
        self.assertEqual(other.requests_seen, [])

    def test_a_redirect_loop_is_bounded(self):
        rc, out, err, images = self.run_fetch(quality="fullsize",
                                              redirect="/api/assets/%s/thumbnail?size=fullsize" % ASSET)
        self.assertNotEqual(rc, 0)
        self.assertIn("redirect", err.lower())
        self.assertEqual(images, [])

    # Cached images are named by asset id alone, so the quality has to be part of
    # what the cache is bound to. Without it, switching to fullsize on a 4K panel
    # changed nothing for photos already cached, and the setting looked dead
    # until eviction happened to replace them.

    def test_a_cached_preview_does_not_answer_a_fullsize_request(self):
        self.server.fullsize_redirect = "original?"
        config, cache = self.write_config("preview")

        first = self.fetch_with(config)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertTrue((cache / "img" / (ASSET + ".jpg")).exists(), first.stdout)

        # Same config again: a cache hit, and no request at all.
        self.server.requests_seen.clear()
        again = self.fetch_with(config)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(self.server.requests_seen, [],
                         "a repeat fetch must be served from the cache")

        # Only the quality differs. The preview must not satisfy it.
        fullsize = config.parent / "fullsize.lua"
        fullsize.write_text(CONFIG.format(port=self.port, key=config.parent / "key",
                                          quality="fullsize", cache=cache))
        self.server.requests_seen.clear()
        second = self.fetch_with(fullsize)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn("cache reset", second.stderr, second.stderr)
        self.assertIn("/api/assets/%s/original" % ASSET,
                      "\n".join(self.server.requests_seen))

    # `check` is step 4 of the README's install. It probed the thumbnail with a
    # bare "http 200 or fail", so a fullsize setup -- which Immich answers with a
    # 302 to /original -- failed the check and blamed asset.view for a redirect.

    def test_check_follows_the_fullsize_redirect_and_passes(self):
        proc = self.run_check(quality="fullsize", redirect="original?")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("asset.download ok", proc.stdout, proc.stdout)
        self.assertIn("/api/assets/%s/original" % ASSET,
                      "\n".join(self.server.requests_seen))

    def test_check_names_the_missing_download_permission(self):
        # Green on the 302 alone would be a lie: the permission belongs to the
        # request after it, so the check has to follow and report the 403.
        proc = self.run_check(quality="fullsize", redirect="original?",
                              deny_original=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("asset.download", proc.stderr)
        self.assertNotIn("asset.view", proc.stderr)

    def test_check_refuses_an_off_host_fullsize_redirect(self):
        # Same rule as the fetch: with originals in S3 the key cannot follow, and
        # a check that says "ok" there would send the user chasing a 403 later.
        other, other_port = fake_immich.start()
        self.addCleanup(other.server_close)
        self.addCleanup(other.shutdown)
        proc = self.run_check(
            quality="fullsize",
            redirect="http://127.0.0.1:%d/steal-key" % other_port)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("another host", proc.stderr)
        self.assertEqual(other.requests_seen, [])


if __name__ == "__main__":
    unittest.main()
